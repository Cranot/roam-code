# Documentation map

Start with the [project README](../README.md) for installation and the product
overview. The user guides are maintained in this repository under
`templates/distribution/landing-page/docs/` and published to
[roam-code.com/docs](https://roam-code.com/docs/). Editing that directory updates
the next website deployment; a Git push alone does not publish the site.

## Choose a guide

| Need | Maintained source |
| --- | --- |
| Understand what Roam is, how to speak about it, and how an agent should trust its output | [Understanding roam-code](understanding-roam.md) |
| Install and run the first analysis | [Getting started](../templates/distribution/landing-page/docs/getting-started.html) |
| Reproduce the checkout example in a temporary project | [Run the Python example](../README.md#why-roam-is-different), [inspect the captured caller list](../templates/distribution/landing-page/data/examples/checkout-impact-2026-09-13.json) |
| Check whether a rewrite keeps the first matching discount | [Compare four inputs](../templates/distribution/landing-page/compare.html#lookup-example), [give the result to a reviewer](../templates/distribution/landing-page/docs/agent-contract.html#handoff) |
| Run Roam in Docker | [Containers, mount permissions and release evidence](containers.md) |
| Find a command or workflow | [User command reference](../templates/distribution/landing-page/docs/command-reference.html), [complete command index](COMMANDS.md) |
| Connect an MCP client | [MCP usage](../templates/distribution/landing-page/docs/mcp-usage.html), [tool inventory](mcp-tools.md) |
| Check MCP protocol support | [Protocol compatibility and handshake tests](mcp-protocol-compatibility.md) |
| Make bounded agent CLI calls | [Agent CLI guide](agent-cli.md) |
| Check extraction support for a language | [Language support](language-support.md) |
| Inspect examples, comparisons, losses and reproduction limits | [Website measurement guide](../templates/distribution/landing-page/measurements.html), [historical record](measurements.md) |
| Understand the index and evidence pipeline | [Architecture](../templates/distribution/landing-page/docs/architecture.html), [agent contract](../templates/distribution/landing-page/docs/agent-contract.html) |
| Diagnose an installation, index, or lock | [Troubleshooting](../templates/distribution/landing-page/docs/troubleshooting.html) |
| Maintain this checkout and validate a change | [Repository maintenance](repository-maintenance.md), [contributing](../CONTRIBUTING.md) |
| Edit and publish the website; maintain shared typography, navigation, and plain-language copy | [Website maintenance](website-maintenance.md) |
| Prepare and publish a package release | [Release guide](releases.md) |
| Integrate CI and SARIF | [CI integration](ci-integration.md) |
| Understand data leaving the machine | [Network boundary](network-boundary.md) |
| Interpret caller counts | [Caller metrics](concepts/caller-metrics.md) |
| Evaluate findings and avoid overclaiming | [Detector evidence and limitations](concepts/detector-evidence.md) |
| Verify a repair, proof bundle, or benchmark claim | [Verification evidence and accounting](concepts/verification-evidence.md) |
| Read a historical installation example | [Fresh-install smoke transcript](fresh-install-smoke.md) |
| Review changes by release | [Changelog](../CHANGELOG.md) |

Examples, benchmark results, and smoke transcripts describe their stated
fixture, version, and measurement date. They are not assertions about today's
repository size or performance. Read the current generated inventory for the
shipped command surface and use `roam <command> --help` for exact flags.

## Documentation authorities

| Content | Authority | Regenerate |
| --- | --- | --- |
| Package version | `pyproject.toml` | Change only for a release, then follow [the release guide](releases.md) |
| Surface counts and release pins | CLI/MCP registries; package identity from `pyproject.toml`; highest `v*` tag with package availability verified separately, as described in [the release guide](releases.md#version-and-release-cadence) | `uv run --no-sync python scripts/sync_surface_counts.py --write` |
| Count blocks, MCP reference, and server cards | Source tool registrations and docstrings | `uv run --no-sync python dev/build_readme_counts.py --apply` |
| Complete command index | `roam surface --json` | `uv run --no-sync python scripts/build_commands_doc.py` |
| Website changelog | `CHANGELOG.md` | `uv run --no-sync python scripts/build_changelog_html.py --write` |
| Code atlas JSON and static SVG | Literal Python imports under `src/roam`; authored area descriptions and layout in the generator | `uv run --no-sync python scripts/build_atlas_data.py`, then `--check`; see [atlas maintenance](website-maintenance.md#code-atlas-showcase) |
| Website primary navigation | `scripts/build_site_navigation.py` | Run with `--write` to synchronize all site pages; omit it for a read-only drift check |
| User guides and troubleshooting | Implemented behavior and executable CLI help | Edit the source guide and verify examples and links |

Keep generated regions generated. Correct a tool's description in its source
docstring before rebuilding the MCP reference. Historical release notes and
measured transcripts retain their original values. Private planning, audit
output, and session notes belong under the ignored `internal/` directory.

See the [documentation checks](repository-maintenance.md#documentation-checks)
for the checks to run before submitting updates.

## Research, experiments, and older material

These documents answer different questions from the current user guides:

| Document | How to use it |
| --- | --- |
| [Sibling patch experiment](sibling-patch-network-v1.md) | Default-off experimental behavior and its trust limits; not a general repair guarantee or an enabled integration. |
| [Fresh-install transcript](fresh-install-smoke.md) | The stated historical fixture and version, not a live installation or performance claim. |

## Keeping the docs useful

Give each procedure one maintained home and link to it from other entry points.
Keep the project README's first-use route ahead of extended reference and
measurement history. Its generated count blocks stay owned by the count builder;
language details live in `language-support.md`, historical measurements in
`measurements.md`, and detailed agent verification in `agent-cli.md`. Preserve
legacy README anchors when moving a section, and rebase relative links in moved
text without rewriting its historical numbers or scope.
When merging guides, preserve existing links and anchors or leave a short pointer.
Keep unique evidence in a dated record; mark what supersedes it instead of
silently rewriting old results. A current handoff should state what is done,
what remains uncertain, and the next bounded task with an acceptance check.

Use public GitHub issues for the community queue. Keep local priorities, raw
reports, release receipts, and private project details under `internal/`; that
folder's catalogue is navigation, not proof that every old proposal is active.

- [Pre-change case tables](case-table.md): propose input partitions, pairwise cases, and helper call-site checks.
