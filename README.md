# roam-code

**Give your coding agent a map of your codebase and checks it can run locally.**

Before changing how checkout rounds a price, which parts of the app should
your agent check? Roam indexes the connections between functions and files
so the agent can look up callers and inspect the code behind each result.

The same CLI and MCP tools let your agent compare an implementation with
alternatives from Roam's algorithm catalog and review a patch for related
code it may have missed. Static checks use local compute without model calls.
Your agent's model usage is separate.

[![PyPI version](https://img.shields.io/pypi/v/roam-code?style=flat-square&color=blue)](https://pypi.org/project/roam-code/)
[![GitHub stars](https://img.shields.io/github/stars/Cranot/roam-code?style=flat-square)](https://github.com/Cranot/roam-code/stargazers)
[![CI](https://github.com/Cranot/roam-code/actions/workflows/roam-ci.yml/badge.svg)](https://github.com/Cranot/roam-code/actions/workflows/roam-ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

<sub>Runs on your machine · free and open source · no account or API key for local analysis · no automatic source-code or telemetry upload</sub>

<!-- BEGIN auto-count:readme-headline-counts -->
<sub>288 commands · 259 MCP tools (17 in the default `core` preset) · 28 languages</sub>
<!-- END auto-count:readme-headline-counts -->

[Connect your agent](#connect-your-agent) · [Try a task](#try-a-task) ·
[Check an edit](#check-the-work-after-an-edit) · [Agent instructions](docs/agent-cli.md) ·
[Documentation](https://roam-code.com/docs/)

## Why Roam is different

Your agent can query the same local index for each question. In a four-function
checkout example, `roam --json impact calculate_total` found three direct
callers. That gives the agent a place to look for tests before it edits any code.

| Caller returned by Roam | A test the agent could propose |
| --- | --- |
| `checkout/orders.py` → `place_order` | Is the amount charged the same as the amount stored? |
| `checkout/preview.py` → `preview_order` | Does the preview agree with checkout for the same basket? |
| `checkout/discounts.py` → `apply_discount` | When a discount creates a fraction of a cent, which step rounds it? |

[Inspect the captured response](https://roam-code.com/data/examples/checkout-impact-2026-09-13.json)
or [walk through the example](https://roam-code.com/#home-example-heading).
The callers come from a synthetic project indexed on September 13, 2026.
The example shows the connections. The questions suggest what to test in
a real checkout. You supply the intended rounding rule and decide what ships.
Refresh the index with `roam index` as code changes.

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
inspect what was missing before relying on the list. The example never
runs a checkout transaction.

</details>

<a id="install--first-four-commands"></a>

## Connect your agent

You need **Python 3.11+**, **Git 2.24+** and a Git repository on Linux, macOS
or Windows. Run the following in the repository root.

**If your agent uses the shell**, install the CLI and build the index.
The first index can download a parser. See the [network boundary](docs/network-boundary.md)
for details on downloads and connected tools.

```bash
pip install roam-code
roam index
roam --json understand
```

Check that the result describes the project you opened. Then [try a task](#try-a-task).

**If your agent uses MCP**, install the MCP extra. This example creates
project configuration and writes the Claude Code connection. To preview
the connection first, leave off `--write`.

```bash
pip install "roam-code[mcp]"
roam init
roam mcp-setup claude-code --write
```

`roam init` builds or reuses the index and creates project configuration.
For `roam mcp-setup <agent> --write`, choose `claude-code`, `cursor`, `windsurf`,
`vscode`, `gemini-cli` or `codex-cli`. Some clients store settings in your home
directory. Follow the [agent setup guide](https://roam-code.com/setup#install-mcp),
restart the client and confirm it can see Roam's tools in the intended repository.

Prefer an isolated installation? Use `pipx install "roam-code[mcp]"` or
`uv tool install "roam-code[mcp]"` in place of the MCP install above.
See also [container setup and limits](docs/containers.md).

<details>
<summary>Inspect a first result yourself</summary>

```bash
roam health
roam preflight <symbol>
```

Replace `<symbol>` with a function or class in your project. Find it with
`roam search <name>`. Inspect the returned locations, findings and missing checks.
See the [historical fresh-install transcript](docs/fresh-install-smoke.md)
for a dated example.

</details>

## Try a task

Pick a function whose callers you know. Replace `calculate_total` in this
prompt with its name and give it to your agent.

> Use Roam to find the definition of `calculate_total` and show me one caller
> with its file and line. Check both in source. Which behavior would you
> test before changing this function? Tell me what you couldn't verify.
> Leave the code unchanged.

With the CLI, the agent can run `roam search calculate_total` and
`roam --json impact calculate_total`. With the default MCP tools, use
`roam_search_symbol` to find the definition and `roam_uses` to inspect
references. If several definitions match, confirm the file before choosing
one. If a known caller is missing, refresh the index, check the source and
keep that caller in the test plan.
[Check the first result](https://roam-code.com/docs/integration-tutorials#validate-connection).

### Try an alternative implementation

`roam algo` can flag repeated list searches and suggest a set or lookup table.
Imagine the checkout now searches for a discount code. The agreed rule is
that the first match wins and a missing code gives 0%. Ask your agent to try
the same inputs with both implementations.

| Rates for `SAVE` in order | Order code | Original search | Table that overwrites each key |
| --- | --- | --- | --- |
| 10% | `SAVE` | 10% | 10% |
| 10%, 25% | `SAVE` | 10% | **25%** |
| 25%, 10% | `SAVE` | 25% | **10%** |
| 10%, 25% | `NONE` | 0% | 0% with a default |

The duplicate rules out this particular rewrite. Reversing the rates shows
why picking the smaller discount would also fail.
[Try the discount example](https://roam-code.com/compare#lookup-example)
to see a Python table that keeps the first match. Check value types, updates,
ordering, duplicates, missing keys and returned positions. Test behavior,
then time the whole operation, including the cost of building the table.
Keeping the existing code can be the right result.

For `roam_algo` over MCP, choose the `review` preset and restart the server.
The default `core` preset omits it.
[Explore algorithm checks](https://roam-code.com/docs/command-reference#algorithm-choices) ·
[Read the evidence limits](docs/concepts/detector-evidence.md).

## Core commands

<!-- BEGIN auto-count:readme-canonical-mention -->
**Start with these five commands.** Use `understand`, `context`, `retrieve`, `preflight`, and `critique` for everyday exploration and change review. You can discover the rest as you need them: **288 commands (281 canonical + 7 aliases) organised into 7 categories**. An alias is another name for the same command; you do not need to memorize them. The remaining ~283 commands beyond those five are detail surface for specialised workflows — they are called by agents on demand, not memorised.
<!-- END auto-count:readme-canonical-mention -->

| Verb | What it does |
|------|--------------|
| `roam understand` | Get an overview of the project and where to start reading |
| `roam context <symbol>` | Read a definition alongside the code that calls it and the code it calls |
| `roam retrieve "<task>"` | Find useful code for a question such as “trace the login flow” |
| `roam preflight <symbol>` | See what a change could affect, including connected code and tests |
| `roam critique` | Review a specific patch for related code you may have missed. Select tracked changes with `--working-tree`. High-severity findings exit 5. |

<details>
<summary>Discover the wider command surface</summary>

<!-- BEGIN auto-count:readme-sarif-surface-mention -->
The full surface spans **7 categories** — Getting Started, Daily Workflow, Codebase Health, Architecture, Exploration, Reports & CI, and Refactoring. Run `roam --help` for the 5-verb core, `roam --help-all` for every command name, and `roam surface --json` for the machine-readable inventory. Every command accepts `roam --json <cmd>` for structured output and `roam --sarif <cmd>` for CI integration (SARIF 2.1.0, honoured by 39 commands).
<!-- END auto-count:readme-sarif-surface-mention -->

</details>

<details>
<!-- BEGIN auto-count:readme-cli-command-list-summary -->
<summary><strong>Full command reference — canonical command list (all 281)</strong></summary>
<!-- END auto-count:readme-cli-command-list-summary -->

Use the [complete command index](docs/COMMANDS.md) or the
[command reference with examples](https://roam-code.com/docs/command-reference).

</details>

## MCP Server

The Model Context Protocol (MCP) lets an agent call Roam tools directly.
Install with the `[mcp]` extra above and follow the
[client-specific setup](https://roam-code.com/docs/integration-tutorials).
The client starts `roam mcp` for the intended project.

<!-- BEGIN auto-count:readme-default-preset -->
**Default preset:** `core` (17 tools: 16 core + `roam_expand_toolset` meta-tool).
<!-- END auto-count:readme-default-preset -->

Call `roam_expand_toolset` to inspect the available presets. To change one,
set `ROAM_MCP_PRESET` in the server's environment and restart it. For example,
choose `review` for `roam_algo` and confirm the tool appears in the client.
See [presets and tool schemas](docs/mcp-tools.md).

**When reading a result**, check the project, resolved definition,
index freshness and scan scope. Inspect errors and `partial_success`.
When a response returns a handle, fetch the needed sections with
`roam_fetch_handle` before drawing conclusions. Keep valid findings from a
partial result and name the evidence still missing.
[CLI evidence handling](docs/agent-cli.md) · [MCP usage](https://roam-code.com/docs/mcp-usage).

<details>
<summary>Default tools and package configuration</summary>

There are 8 selectable presets (`core`, `review`, `refactor`, `debug`, `architecture`, `compliance`, `compile-curated`, `full`).
Choose by the task; the [preset guide](docs/mcp-tools.md) explains their contents.

<!-- BEGIN auto-count:readme-mcp-core-preset-tools -->
Core preset tools: `roam_alerts`, `roam_ask`, `roam_batch_search`, `roam_coupling`, `roam_dead_code`, `roam_deps`, `roam_diagnose_issue`, `roam_fetch_handle`, `roam_file_info`, `roam_grep`, `roam_metrics`, `roam_prepare_change`, `roam_search_symbol`, `roam_taint`, `roam_understand`, `roam_uses`.
<!-- END auto-count:readme-mcp-core-preset-tools -->

`roam_ask` (CLI `roam ask`) routes a supported question to the
31-recipe registry without calling a model.

<!-- BEGIN auto-count:readme-mcp-tool-list-link -->
The full 259-tool table with descriptions lives in [`docs/mcp-tools.md`](docs/mcp-tools.md).
<!-- END auto-count:readme-mcp-tool-list-link -->

**Which preset ships where.** The Claude Code plugin selects `core` for a
smaller tool list. This repository's own `.mcp.json` selects `full` so agents
working on Roam can test the wider surface. The difference is intentional.

</details>

<!-- MCP Registry ownership token: keep identical to server.json -> name. -->
<!-- mcp-name: io.github.cranot/roam-code -->

## Integration with AI coding tools

Use the [integration guides](https://roam-code.com/docs/integration-tutorials)
for supported clients and project instructions. Review generated instructions
before adding them to an existing agent configuration.

```bash
roam describe --agent-prompt
```

This prints guidance for your agent. Check the first response against a known
definition to confirm that the connection works. The [agent CLI guide](docs/agent-cli.md)
covers bounded calls and incomplete output.

<a id="the-compiler--your-agents-first-token-already-knows-the-answer"></a>

## Context for your agent

Roam's task compiler can attach callers, recent changes or source around a
reported bug to a prompt. Preparation runs locally without a model call.
Your agent can send that context to its configured model provider.
To combine preparation with post-edit checks in Claude Code, review
`roam hooks claude` before writing the optional hooks.

```bash
roam hooks claude --write
```

Run from the initialized project. Undo with `roam hooks claude --uninstall --write`.
The prompt can proceed if context preparation fails. When the Stop hook runs
after an edit, it blocks on failing, unavailable, malformed or incomplete
verification. Check [hook compatibility](docs/agent-cli.md#automatic-claude-hooks)
for your installed version and verify that both hooks actually run.

[compile-code](https://github.com/Cranot/compile-code) provides a dedicated
driver for the same preparation-and-verification loop.
[Historical comparisons and losses](docs/measurements.md#agent-workflow-comparisons--mayjuly-2026)
are dated experiments, not a promise for your model or repository.

### Check the work after an edit

For a tracked edit in a trusted checkout, inspect `git diff HEAD` first.
The patch below includes staged and unstaged tracked changes. Additions
still untracked by Git fall outside that patch.

```bash
roam index
roam --json critique --working-tree
roam --json verify --auto
```

Read each result separately. `critique` reviews the patch against the index.
`verify --auto` chooses checks based on what changed and can run project
commands depending on configuration. Inspect `summary.checks_run` and the
individual results for scope, skips and failures. Run your required tests
and check that an assertion covers the requested behavior.

**Leave a check the next person can repeat.** For the discount example,
give the next reviewer the duplicate `SAVE` records, the agreed first-match
rule and the test command. Record the expected 10% separately from the
observed value. Identify any cases left untested and revisit the decision
if the owner changes the rule.
[Agent change packet](templates/examples/agent-change-packet.md) ·
[Verification workflow](docs/agent-cli.md#check-the-work-after-an-edit).

## CI/CD integration

Use the [CI integration guide](docs/ci-integration.md) for GitHub, GitLab,
Jenkins, Azure or Bitbucket. Generate configuration explicitly with
`roam ci-setup --platform github --write` or `roam init --with-ci=github`;
plain `roam init` does not change CI configuration.

<details>
<summary>GitHub Actions example</summary>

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
      - uses: Cranot/roam-code@v14.2.3
        with:
          version: '14.2.3'
          commands: health
          gate: "score>=70"
          sarif: 'true'
          comment: 'true'
```

Review permissions and pin actions to reviewed commit SHAs before adoption.
A quality-score gate is one configured check, not permission to merge.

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

`roam guard-pr` gathers a change's review record, including what changed,
which checks were required, what ran and what remains missing. Use `--ci` or
`--strict` when it must gate CI. Reporting-only mode can exit 0 with a
blocking verdict.

```bash
roam guard-pr --ci --output guard.md
```

The [adoption guide](templates/examples/roam-guard-pr.README.md) covers verdicts,
exit codes, rules, and CI setup. [Verification evidence](docs/concepts/verification-evidence.md)
explains what a saved record establishes. Signed records can reveal later
changes to evidence. Review the supplied claims and check coverage separately.

## Best for

Try Roam when an agent needs to trace a change across files, examine a
replacement algorithm or hand a review to someone else. Pick one recent
change and compare the results with your normal workflow. Did the agent
find a caller you would have missed? Did the extra check change a decision?
Count false positives and setup time before adding a gate.

### When NOT to use Roam

For a single text match, use ripgrep. For precise types, use the compiler
or a language server backed by it. Run the application or its tests to
observe behavior. A small script may be quicker to read directly.

### What's measured vs advisory

The [measurement record](docs/measurements.md) separates historical agent
comparisons, held-out repair-sibling retrieval results, and unmeasured detector
accuracy. It preserves losses and limitations alongside wins. No general
accuracy or savings claim follows from a passing regression suite.

<a id="tier-1--full-extraction-dedicated-parsers"></a>

## Language Support

Python, JavaScript, TypeScript, Go, Rust, Java, C#, PHP, Ruby, Salesforce and more.
The [language support table](docs/language-support.md) lists extractors and
supported constructs. Extraction depth varies by language and framework;
a recognized file extension is not complete semantic or runtime coverage.

## Performance

Indexing cost depends on your source, Git history, machine and parser cache.
Refresh with `roam index` after changes; unchanged source can be reused.
[Historical timings and benchmark results](docs/measurements.md#timing-notes--historical-readme-record)
are context, not a latency promise. Measure the commands your workflow uses.

## How It Works

Roam discovers files, parses source, extracts symbols, resolves references,
and stores the local model in SQLite. Graph analysis, Git history, detector
rules and supported experiments supply different kinds of observations.

[See the architecture](https://roam-code.com/docs/architecture) and
[explore the illustrative code atlas](https://roam-code.com/explore).
Exclude paths with `.roamignore` or `roam config --exclude "*.proto"`.

## How Roam Compares

Try the [saved-field exercise](https://roam-code.com/compare#saved-field)
with your current tools. Can a reviewer tell when an update silently resets
a field? Compare the investigation with Roam's indexed connections and local
checks available to the same agent. The MCP inventory is 259 (17 in default core preset).
Choose tools for the question you need to answer.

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

**Does Roam send any data externally?**
Roam runs static analysis locally. It does not automatically upload source code,
indexes, findings or telemetry, or check for updates. On a cold cache,
`tree-sitter-language-pack` can download a checksum-verified parser bundle.
Connected agents can send tool output to their providers. Optional MCP
summarization can send report content, including code snippets, to a model.
Review the [network boundary](docs/network-boundary.md) before enabling
online features. Preview a metrics payload with `roam metrics-push --dry-run`.

**Can Roam run in air-gapped environments?**
Yes. Install the dependencies and prewarm the parser cache on each target
platform with `roam index --force` while connected. Follow the
[air-gapped workflow](docs/network-boundary.md#air-gapped-operation).
Project commands launched by `roam verify` or hooks have their own network
behavior. Enforce your network policy around those commands as well.

**Does Roam modify my source code?**
Indexing stores local state in `.roam/` by default and leaves source files
unchanged. `roam init` also creates project configuration. Edit commands such
as `roam mutate` preview changes by default and require `--apply` to write them.

**Can I control where and when the index is built?**
Set `ROAM_DB_DIR` or use `roam config --set-db-dir` for a per-project
location. This redirects the database, `index.lock` and `index.state`.
Ledgers, response evidence and other requested artifacts retain their own paths.
Stop older indexers before changing locations or upgrading. Use a single
writer version for each store.

Set `ROAM_NO_AUTO_INDEX=1` to refuse implicit builds. An analysis command
needing a missing or incomplete index exits `3` with a structured refusal in
JSON mode. You can still build explicitly with `roam index` or `roam init`.

**How does Roam handle monorepos and multi-repo projects?**
Index a monorepo from its root. For separate repositories, index each one
first. In their parent directory run `roam ws init frontend backend` with
your directory names, then `roam ws resolve` to look for API connections.
Inspect matches with `roam ws context` or `roam ws trace` and confirm both
ends in source.

**Is Roam compatible with SonarQube / CodeScene?**
You can run them in separate steps of the same CI pipeline. To publish
supported Roam results to GitHub Code Scanning, configure an explicit
[SARIF upload](#cicd-integration).

**Does Roam satisfy SOC 2 / ISO 42001 / EU AI Act on its own?**
No. Configured Roam workflows can produce supporting records: `ChangeEvidence`
packets, a run ledger, and audit-trail records. Read which checks and supplied
decisions were captured, and which evidence is missing. These records do not
authenticate who acted or prove complete coverage. Roam does not certify;
framework applicability and assessment need appropriate specialist review.

**What's the difference between the free CLI and Roam Review / Cloud / PR Replay?**
The CLI and MCP tools are free under Apache 2.0; their static checks run locally
without model calls. Your agent's model usage is separate. <!-- replay-offer:paid:readme-faq -->PR Replay offers a
free local sample; see [PR Replay](https://roam-code.com/audit) for report availability.<!-- /replay-offer -->
Roam Review and Roam Cloud are planned hosted products, not available to
subscribe to. See [pricing and availability](https://roam-code.com/pricing).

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

| Problem | Solution |
|---------|----------|
| `roam: command not found` | Ensure install location is on PATH. For `uv`: `uv tool update-shell` |
| `Another indexing process owns the workspace` | Wait for the active writer and run `roam doctor`. A live or unprovable owner requires investigation; preserve `.roam/index.lock` and the lifecycle marker. Proven abandoned generations are recovered by the indexer. |
| `database is locked` | Finish the active indexer or watcher, close other database writers, and check for cloud-sync interference. Then retry `roam index`; rebuilding does not bypass a live SQLite lock. |
| `ROAM_NO_AUTO_INDEX` refusal (exit 3) | Run `roam index` explicitly after selecting the intended project and store, or unset the opt-out to restore automatic cold-start builds. JSON refusals distinguish missing and incomplete indexes without opening the database. |
| Unicode errors on Windows | `chcp 65001` for UTF-8 |
| Symbol resolves to wrong file | Look for other definitions with `roam search MyFunction --full`. Try a path hint such as `roam symbol src/model.py:MyFunction`. Confirm the returned path and declaration before acting. |
| Health score seems wrong | `roam health --explain` for score contributions; use `roam --json health` for structured findings. The architectural score is separate from test and environment health. |
| Index stale after `git pull` or a commit | `roam index` refreshes source and Git metadata, including commits with unchanged file contents. Use `roam index --force` to rebuild derived index data. |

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

This is a historical CLI recording, not a live run or a current-output contract.
Use the linked guides above for the maintained workflow.

</details>

## What's New

<a id="v133-released-2026-05-19--mcp-runtime-security--ux-polish"></a>
<a id="v132-released-2026-05-16--evidence-freshness--resolution-disclosure"></a>
<a id="v131-released-2026-05-15--pattern-2-propagation--shared-yaml-helper--3-flagship-silent-fallback-seals"></a>
<a id="v130-released-2026-05-13--agent-os-substrate--laravel-idioms--vue-sfc"></a>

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
project state as well as the rebuildable index; uninstalling the package does
not require deleting it.

## Contributing

```bash
git clone https://github.com/Cranot/roam-code.git
cd roam-code
uv sync --locked --no-default-groups --extra dev --group ci --python 3.12
uv run --no-sync pytest tests/test_basic.py -n 0
```

Follow [CONTRIBUTING.md](CONTRIBUTING.md) for the full test/release gates and
[the documentation map](docs/README.md) for maintained guides and references.

Good first contributions: add a [Tier 1 language](src/roam/languages/) (see `go_lang.py` or `php_lang.py` as templates), improve reference resolution, add benchmark repos, extend SARIF converters, add MCP tools. Please open an issue first to discuss larger changes.

## License

[Apache 2.0](LICENSE)
