# CI Integration

Two supported paths:

1. **Plain pip** -- `pip install "roam-code==14.4.0"`, run any commands, upload SARIF
   yourself. Works on every CI platform (GitHub Actions, GitLab CI, Jenkins,
   Azure Pipelines, BitBucket, CircleCI, ...).
2. **Composite GitHub Action** -- `uses: Cranot/roam-code@v14.4.0`. Adds sticky
   PR comments, guardrail-enforced SARIF upload, and quality gates with one
   block.

Pick the plain pip path if you want explicit control or are not on GitHub
Actions; pick the composite action if you want the batteries-included PR
experience. Both share the same underlying CLI and SARIF output.

## Quickstart -- plain pip (any CI)

Copy this minimal workflow into `.github/workflows/roam.yml`:

```yaml
name: Roam scan
on: [push, pull_request]
permissions:
  contents: read
  security-events: write  # required for SARIF upload
jobs:
  roam:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5 # v4.3.1
        with:
          persist-credentials: false
      - uses: actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065 # v5.6.0
        with:
          python-version: "3.12"
      - run: |
          python -m pip install --disable-pip-version-check "roam-code==14.4.0"
          python -m pip check
      - run: roam init
      - run: roam --sarif health > roam-health.sarif
      - uses: github/codeql-action/upload-sarif@03e4368ac7daa2bd82b3e85262f3bf87ee112f57 # v3.36.0
        with:
          sarif_file: roam-health.sarif
```

Results appear in the PR's **Security** tab under **Code scanning alerts**.

## Generate a template for your CI provider

From the repository root, preview the configuration for your provider. For
example, `roam --json ci-setup --platform gitlab` returns the proposed
`output_path` and rendered `template`. Review the install version, triggers,
permissions, log visibility and upload settings before writing the file.

Choose **one** of these commands. If the file already exists, Roam leaves
it in place. Use the preview to merge changes into your current pipeline.

```bash
roam ci-setup --platform github --write     # writes .github/workflows/roam.yml
roam ci-setup --platform gitlab --write     # writes .gitlab-ci.roam.yml
roam ci-setup --platform jenkins --write    # writes Jenkinsfile.roam
roam ci-setup --platform azure --write      # writes azure-pipelines.roam.yml
roam ci-setup --platform bitbucket --write  # writes bitbucket-pipelines.roam.yml
```

- **GitHub.** The generated workflow runs on pull requests targeting
  `main` or `master`. The [example in Roam's repository](../.github/workflows/roam.yml)
  uses a manual trigger. If you copy that example to your default branch,
  [run it from the Actions tab](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow).
- **GitLab, Jenkins, Azure and Bitbucket.** The generated files have separate
  names. Merge the relevant jobs into your active configuration, or point
  the provider at the generated file where supported. For a new pipeline
  using conventional filenames, use `.gitlab-ci.yml`, `Jenkinsfile`,
  `azure-pipelines.yml` or `bitbucket-pipelines.yml`, respectively.

Run a trial on your CI provider. Confirm the installed version, inspect the
command results and verify that any requested artifacts actually arrived.
Generating a file alone cannot check the hosted runner or its permissions.

## Quickstart -- composite GitHub Action

Copy this workflow into your repository at `.github/workflows/roam.yml`:

```yaml
name: roam-code Analysis

on:
  pull_request:
    branches: [main, master]
  push:
    branches: [main, master]

permissions:
  contents: read
  pull-requests: write
  security-events: write  # Required for SARIF upload

jobs:
  analyze:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5 # v4.3.1
        with:
          fetch-depth: 0
          persist-credentials: false

      # The readable tag is shown here. For production,
      # replace the tag with its reviewed 40-character SHA (see below).
      - uses: Cranot/roam-code@v14.4.0
        with:
          version: '14.4.0'
          allow-latest: 'false'
          commands: 'health pr-risk'
          sarif: 'true'
          comment: 'true'
          gate: 'health_score>=60'
```

For production, pin `Cranot/roam-code` to the reviewed 40-character commit SHA
behind the chosen release tag. Keep the version comment beside the SHA so
Dependabot can propose reviewable updates. GitHub protects the tag of an
[immutable release](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases)
from being moved while that release exists; an ordinary tag does not provide
that protection by itself.

This example pins the Action source and the installed PyPI package separately.
Check both values when copying an example from an older release. On a pull
request, check the job log and confirm that the configured comment and SARIF
upload succeeded. For automation, inspect the [Action outputs](#outputs)
including `exit-code` and, for `health`, a `health-score` between 0 and 100.

## Inputs

| Input | Default | Description |
|-------|---------|-------------|
| `version` | `14.4.0` | Exact roam-code version to install from PyPI. The explicit `source` mode installs from the selected action checkout; `latest` requires `allow-latest: true`. URLs, VCS references, pip options, whitespace, and local-version suffixes are rejected. |
| `allow-latest` | `false` | Explicit opt-in required when `version: latest` is requested. This keeps the mutable package path visible in review. |
| `commands` | `health` | Space-separated roam commands to run. Each command produces JSON output that feeds into the PR comment and quality gate. |
| `changed-only` | `false` | Incremental CI mode. Adapts supported commands to changed files and transitive dependents (when detectable). |
| `changed-depth` | `3` | Dependency depth used when computing changed+dependent file scope in `changed-only` mode. |
| `base-ref` | _(auto)_ | Optional explicit base ref/SHA for incremental mode. Default is PR base SHA (or push `before` SHA). |
| `sarif` | `false` | When `true`, exports SARIF for the selected SARIF command set and uploads a guarded combined SARIF file to GitHub Code Scanning. Requires `security-events: write` permission. |
| `sarif-commands` | `auto` | Space-separated commands to export via `--sarif`. `auto` selects from the Action's reviewed auto-upload subset of `commands`, falling back to `health` when none match. An explicit list can select other CLI SARIF emitters; see "Composite-action SARIF mode" below. |
| `sarif-category` | `roam-code` | Base SARIF upload category. The action appends job/runtime suffixes to reduce collisions. |
| `sarif-max-runs` | `20` | Pre-upload guardrail: maximum runs kept in combined SARIF. Extra runs are dropped from the tail with a warning. |
| `sarif-max-results` | `25000` | Pre-upload guardrail: maximum results per run. Extra results are dropped from the tail with a warning. |
| `sarif-max-bytes` | `10000000` | Pre-upload guardrail: maximum SARIF JSON bytes (conservative cap before upload). |
| `comment` | `true` | When `true` and running on a pull request, upserts one marker-managed sticky PR comment (idempotent) and removes duplicate sticky comments if they exist. Requires `pull-requests: write` permission. |
| `gate` | _(empty)_ | Quality gate expression. Supports scalar checks (`key>=value`) and trend-aware functions (`velocity(metric)<=0`, `direction(metric)!=worsening`). The action exits with code 5 when the gate fails. |
| `gate-strict` | `false` | Make an unevaluated gate fail the job with exit 5. An unevaluated gate is always disclosed; without strict mode it is advisory. |
| `cache` | `true` | Cache pip packages and the `.roam/` SQLite index between runs for faster incremental analysis. |
| `python-version` | `3.11` | Python version to use. Supports 3.11 through 3.13 (roam-code requires Python 3.11+). |

The default shown here describes `action.yml` on the current main branch.
An older or immutable Action revision keeps the default committed in that
revision: selecting an Action tag does not automatically select the same PyPI
package version. Every copied example therefore sets `with.version` explicitly.
The templates bundled with an installed CLI are also fixed at that release's
build time. Review the Action source pin and `with.version` in generated
workflows when upgrading; a newer CLI does not rewrite an existing workflow.
The exact package pin selects the first-party roam-code artifact. Its
transitive dependencies still follow that package version's declared PyPI
ranges, because a copied downstream action cannot consume this repository's
`uv.lock`. Repositories requiring a byte-for-byte dependency graph should
check out roam-code and materialize `uv.lock`, as Roam's own source workflows
do. `version: latest` trades that release-level reproducibility for automatic
first-party upgrades and therefore requires `allow-latest: 'true'`.
`version: source` is intended for prerelease validation of a selected action
checkout. It installs only from the action's validated `github.action_path`,
requires matching non-editable PEP 610 provenance, and has no PyPI fallback.
It binds first-party Roam code to that checkout, while transitive dependencies
still follow declared package ranges rather than this repository's `uv.lock`.

## Outputs

| Output | Description |
|--------|-------------|
| `health-score` | The health score (0-100) if the `health` command was included. |
| `exit-code` | The exit code from analysis. `0` = success, `5` = gate failure, `1` = error. |
| `sarif-file` | Path to the generated SARIF file (when `sarif` is `true`). |
| `sarif-category` | Resolved category used for SARIF upload. |
| `sarif-truncated` | `true` when SARIF guardrails dropped runs/results before upload. |
| `sarif-results` | Final SARIF result count after guardrails. |
| `changed-only` | Whether incremental mode was enabled. |
| `base-ref` | Resolved base ref/SHA used for incremental mode. |
| `affected-count` | Number of changed+dependent files detected for incremental mode. |
| `gate-state` | `passed`, `failed`, or `unevaluated` when a configured gate runs; empty when no gate was requested. An evaluated failure takes precedence over an unchecked expression. |

## Quality Gates

Quality gates let you enforce minimum standards on every PR. The gate
expression is evaluated against the JSON summary of each analysis command.

### Gate expression syntax

```
key operator value
```

Where:

- `key` is any field in the JSON summary (e.g., `health_score`, `tangle_ratio`, `risk_score`, `issue_count`)
- `operator` is one of: `>=`, `<=`, `>`, `<`, `=`
- `value` is a number

Trend-aware functions are also supported:

- `latest(metric)` — latest value from trend payloads
- `delta(metric)` — first-to-last change over the trend window
- `slope(metric)` — per-snapshot slope
- `velocity(metric)` — worsening velocity (positive means trending worse)
- `direction(metric)` — semantic direction (`improving`, `worsening`, `stable`)

You can combine multiple expressions with commas:

```yaml
gate: 'health_score>=70,velocity(cycle_count)<=0'
```

### Examples

```yaml
# Require health score of at least 70
gate: 'health_score>=70'

# Require tangle ratio below 5%
gate: 'tangle_ratio<=5'

# Require zero critical issues
gate: 'issue_count=0'

# Fail if cycle count is accelerating in a bad direction
gate: 'velocity(cycle_count)<=0'

# Require trend direction to avoid worsening health
gate: 'direction(health_score)!=worsening'
```

### Gate failure behavior

When a gate fails, the action:

1. Prints an error annotation with the actual vs required value
2. Exits with code **5** (distinct from code 1 for crashes)
3. Marks the check as failed in the PR

### Gates that could not be evaluated

A gate expression naming a metric none of the commands you ran produced —
or a trend function on a repository with fewer than two stored snapshots —
cannot be evaluated at all. That is a third outcome, not a pass:

| `gate-state` | Meaning |
|---|---|
| `passed` | Every expression was evaluated and satisfied |
| `failed` | At least one expression was evaluated and violated, even if another could not be evaluated |
| `unevaluated` | No evaluated expression failed, but at least one expression matched no compatible payload |

`unevaluated` always prints an `::error::` annotation naming the expression,
and the PR comment reads `Quality Gate: NOT EVALUATED`. It does **not** fail
the job by default: a repository's first CI run has one stored snapshot, so
`direction(metric)` and `delta(metric)` are unevaluable through no fault of
the repository, and blocking there would be red on a run where nothing is
wrong. Set `gate-strict: true` to make an unevaluable gate exit 5 as well:

```yaml
- uses: Cranot/roam-code@v14.4.0
  with:
    version: '14.4.0'
    gate: 'direction(health_score)!=worsening'
    gate-strict: 'true'
```

Read the public `steps.<id>.outputs.gate-state` output to distinguish an
evaluated pass from an unevaluated gate. `gate-passed` is an internal step
output, not a public composite-Action output; its internal tokens are `true`,
`false`, and `unknown`, not a boolean contract for downstream workflows.
When the `gate` input is empty, the gate step is skipped and `gate-state` is
empty; that is not a passed check.

## SARIF Integration

### Commands that emit SARIF

A growing set of commands honour the global `--sarif` flag. The authoritative
list lives at `src/roam/cli.py` -- `_SARIF_CONSUMERS` (drift-guarded by
`tests/test_sarif_consumer_list.py`). To print the current list at any time:

```bash
roam --help 2>&1 | grep -A1 -- '--sarif'
```

The current set (alphabetical):

```
affected-tests, algo, audit-trail-conformance-check, auth-gaps, bus-factor,
check-rules, clones, collapse, complexity, critique, dark-matter, dead,
delete-check, doc-drift, duplicates, fan, flag-dead, health, hotspots,
impact, laws, llm-smells,
missing-index, n1, orphan-imports, orphan-routes, over-fetch, partition,
py-modern, py-types, rules, secrets, smells, stale-refs, supply-chain,
taint, test-impact, verify-imports, vulns
```

Any other command run with `--sarif` falls back to its native JSON envelope
-- no error, just no SARIF.

### Upload to GitHub Code Scanning

Use the official CodeQL upload step pinned to its reviewed release commit:

```yaml
- run: roam --sarif health > roam-health.sarif
- uses: github/codeql-action/upload-sarif@03e4368ac7daa2bd82b3e85262f3bf87ee112f57 # v3.36.0
  with:
    sarif_file: roam-health.sarif
    category: roam-health          # optional; distinguishes multiple uploads
```

After upload, findings appear in the PR's **Security tab > Code scanning
alerts**, get auto-deduplicated across pushes via SARIF's `partialFingerprints`,
and can block merges when severity gates trip (configure via repo Security
settings > Code scanning > Tool configuration).

Requires `security-events: write` permission and a repository with Code
Scanning available. Check the upload step's result; an unavailable or skipped
upload does not establish that findings reached GitHub.

### Composite-action SARIF mode

When using the composite action with `sarif: 'true'` it performs the
equivalent flow with extra guardrails:

1. Generates SARIF per command from `sarif-commands` (or the Action's `auto` subset)
2. Merges SARIF runs into one payload
3. Applies upload guardrails (`sarif-max-runs`, `sarif-max-results`, `sarif-max-bytes`)
4. Uploads via `github/codeql-action/upload-sarif` using resolved `sarif-category`
5. Emits truncation warning metadata when guardrails drop findings

`auto` uses `_SUPPORTED_SARIF` in `action.yml`, an intentionally narrower
reviewed list than the CLI's `_SARIF_CONSUMERS`. If none of the requested
analysis commands are on that list, the Action generates `health` SARIF.
Set an explicit `sarif-commands` list to select other CLI SARIF emitters, and
check generation warnings and upload outputs: an empty or invalid result is
not an uploaded finding set. These choices affect SARIF generation, not which
commands supplied JSON to the quality gate.

#### Guardrail Notes

- `sarif-max-runs` and `sarif-max-results` align with documented GitHub SARIF
  scale constraints.
- `sarif-max-bytes` is a conservative pre-upload byte cap to reduce failed
  uploads on large payloads.
- If truncation occurs, use `sarif-truncated` and `sarif-results` outputs to
  surface that in downstream CI steps.

### Best practices

- **One category per command.** Set `category: roam-<cmd>` on each upload so
  GitHub doesn't merge unrelated findings into one alert stream.
- **Upload incrementally.** Run SARIF-emitting commands in parallel jobs and
  upload each result separately -- faster feedback, finer-grained gating.
- **Pin the roam-code version** in CI (`pip install roam-code==<version>`) so
  a release with new rules does not silently re-open a wave of alerts.
- **Combine with `--json` gates.** SARIF is for humans browsing the Security
  tab; use `roam --json health` + a `jq` check (or the composite action's
  `gate:` input) to fail the build on hard thresholds.

### Example: example findings shown by `roam --sarif health`

- `health/cycle` -- Dependency cycles
- `health/god-component` -- Components with excessive coupling
- `health/bottleneck` -- High-betweenness bottleneck symbols
- `health/layer-violation` -- Architectural layer violations

## Caching

When `cache: 'true'` (default), the action caches:

1. **pip packages** -- Keyed on OS, Python version, and roam-code version.
   Avoids re-downloading roam-code and its dependencies on every run.

2. **`.roam/` directory** -- The SQLite index database. Keyed on OS and a
   hash of all source files (`*.py`, `*.js`, `*.ts`, `*.go`, etc.). When
   source files change, the cache misses and `roam init` rebuilds only the
   changed files (incremental indexing).

Cache hits can avoid repeated downloads and reuse unchanged index data.
Actual analysis time depends on repository size, changed files, and the
commands selected; a cache hit is not a fixed runtime guarantee.

## Changed-only Mode

Set `changed-only: 'true'` to run incremental PR analysis.

- The action resolves a base ref (PR base SHA by default) and computes changed
  plus transitive dependent files via `roam affected`.
- Supported commands are auto-adapted:
  - `verify`, `syntax-check`, `test-gaps`, `suggest-reviewers`, `file` get the
    affected file set.
  - `pr-risk`, `pr-diff`, `semantic-diff`, `affected`, `api-changes` get
    base/range aware flags.
- Unsupported commands still run in normal full-repo mode.

Example:

```yaml
- uses: Cranot/roam-code@v14.4.0
  with:
    version: '14.4.0'
    commands: 'verify pr-risk api-changes'
    changed-only: 'true'
    changed-depth: '3'
```

## Commands Reference

Any roam command can be passed via the `commands` input. Common choices:

| Command | What it does |
|---------|-------------|
| `health` | Overall health score (0-100), cycles, god components, bottlenecks |
| `pr-risk` | PR risk score based on changed files, blast radius, coupling |
| `complexity` | Cognitive complexity analysis with severity ratings |
| `dead` | Dead code detection (unreferenced exports) |
| `debt` | Technical debt inventory |
| `fitness` | Fitness function evaluation against project rules |
| `breaking` | Detect breaking API changes |
| `conventions` | Naming convention violations |

Run `roam --help-all` for all 290 commands.

## Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success -- analysis completed, no gate failures |
| 1 | Error -- unexpected failure or crash |
| 2 | Usage error -- invalid arguments or flags. `roam doctor` also uses 2 for "a blocking environment check failed", with perfectly valid arguments |
| 3 | Missing or incomplete index with `ROAM_NO_AUTO_INDEX` enabled; run `roam index` explicitly |
| 4 | `needs_review` -- a guard verdict (`verdict`, `guard-pr`, `proof-bundle`) requires a human. Re-running produces the same answer, so do not retry |
| 5 | Gate failure -- quality gate check failed, **or** the check could not run at all. A gate that could not measure does not report success |
| 6 | Partial -- completed with warnings or skipped sections |
| 130 | Interrupted -- SIGINT / Ctrl-C. A script branching only over 0-6 falls through every arm here |

`roam exit-codes` prints this same table from the source of truth, so a script
can read it instead of copying it.

Do not infer complete analysis from exit 0 alone. Commands can return useful
partial results with `partial_success: true`, truncation, or skipped checks.
Inspect the JSON summary and per-check state; exit 6 is not a universal signal
for every incomplete result. A configured but unevaluated Action gate is
advisory unless `gate-strict` is enabled, as described above.

## Advanced Examples

### Multiple commands with strict gate

```yaml
- uses: Cranot/roam-code@v14.4.0
  with:
    version: '14.4.0'
    commands: 'health complexity dead'
    sarif-commands: 'health complexity dead'
    sarif-category: 'roam-code-pr-${{ github.ref_name }}-${{ matrix.python-version }}'
    gate: 'health_score>=80'
    sarif: 'true'
```

### PR risk only, no comment

```yaml
- uses: Cranot/roam-code@v14.4.0
  id: roam
  with:
    version: '14.4.0'
    commands: 'pr-risk'
    comment: 'false'

- name: Check risk score
  if: steps.roam.outputs.exit-code != '0'
  run: echo "Analysis found issues (exit ${{ steps.roam.outputs.exit-code }})"
```

### Exact release without caching

```yaml
- uses: Cranot/roam-code@v14.4.0
  with:
    version: '14.4.0'
    cache: 'false'
    commands: 'health'
```

### Use outputs in subsequent steps

```yaml
- uses: Cranot/roam-code@v14.4.0
  id: analysis
  with:
    version: '14.4.0'
    commands: 'health'

- name: Report health score
  run: echo "Health score is ${{ steps.analysis.outputs.health-score }}"
```

## Troubleshooting

### "Permission denied" on SARIF upload

Add `security-events: write` to your workflow permissions:

```yaml
permissions:
  security-events: write
```

### Comment not appearing on PRs

Add `pull-requests: write` to your workflow permissions:

```yaml
permissions:
  pull-requests: write
```

### Slow first run

The first run builds the index. Subsequent runs can reuse a restored compatible
index and update changed files; a missing or incompatible cache needs a rebuild.
Measure the index and analysis steps separately on your repository. A cache hit
does not establish a fixed runtime or guarantee that a costly analysis is fast.

A completely cold runner may also retrieve one checksum-verified parser bundle.
`tree-sitter-language-pack` serializes concurrent first use, publishes cache
files atomically, and retains the bundle so later grammar loads are local. Cache
the grammar-pack directory between runs, or run `roam index --force` while
egress is available before enforcing an air-gap policy.

### Gate expression not matching

The gate key must exactly match a field in the JSON summary. Run
`roam --json health` locally to see available fields:

```bash
roam --json health | python3 -m json.tool | grep -A5 '"summary"'
```
