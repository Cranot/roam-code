---
name: roam
description: >
  Use the roam-code CLI to explore a codebase, trace dependencies, compare
  algorithm choices, select tests, review a patch or compare saved results
  from a rewrite. Install with `pip install roam-code`. Run `roam index` in
  the project for source queries. The algorithm catalog also works before
  indexing.
---

# Roam — Investigate Code, Compare Approaches and Check Changes

**Repository:** <https://github.com/Cranot/roam-code>

Roam gives coding agents a local index and a library of reusable checks. Start
with a behavior to preserve or a decision to make. Check the source behind a
reported connection and name any missing evidence.

Before indexing, try `roam --json --budget 0 algo --list-tasks --task nested-lookup`. Inspect `tasks[0].review.cases`. If every match counts, two matching rows on each side must produce four pairs. Confirm the rule for your project before using the example as a test.

## Setup

For source queries, install Roam and index the project. Replace sample paths and symbols with your own. For paired results, follow the [case format](https://roam-code.com/docs/command-reference#refund-example).

```bash
pip install roam-code   # or: pipx install roam-code
cd <project-root>
roam index              # build or refresh the local index
```

After `git pull` or major changes, run `roam index` to refresh.
Use `roam index --force` when you need a full rebuild.

## Command Decision Table

Use this table to pick the right command for the situation:

| Situation | Command |
|-----------|---------|
| First time in a repo | `roam understand` then `roam tour` |
| Need a compact codebase overview | `roam map` or `roam minimap` |
| Find a symbol by name | `roam search <pattern>` |
| Need files to read for a symbol | `roam context <symbol>` |
| Inspect a file's structure | `roam file <path>` |
| Inspect a directory | `roam module <path>` |
| Before modifying a symbol | `roam preflight <symbol>` |
| What could a change affect? | `roam impact <symbol>` |
| Blast radius of uncommitted changes | `roam diff` |
| Debugging a failure | `roam diagnose <symbol>` |
| Which tests might exercise a symbol? | `roam affected-tests <symbol>` |
| Check codebase health | `roam health` |
| Find hotspots (churn x complexity) | `roam weather` |
| Detect dead/unused code | `roam dead` |
| PR risk assessment | `roam pr-risk` |
| Find dependency paths | `roam trace <source> <target>` |
| Which indexed symbols call or import this? | `roam uses <symbol>` |
| Compare a repeated lookup with alternatives | `roam algo --task nested-lookup` |
| Compare results your harness captured for the same inputs | `roam --json case-table path.py:function --cases ../cases.json` |
| Side effects of a function | `roam effects <symbol>` |
| Safe to delete? | `roam safe-delete <symbol>` |
| Simulate a refactor | `roam simulate move|extract|merge|delete` |

## Core Workflow

### 1. Orientation (first time in a repo)

```bash
roam understand        # tech stack, architecture, health, conventions
roam tour              # onboarding: key symbols, reading order, entry points
roam map               # project skeleton with top symbols by PageRank
```

### 2. Before Making Changes

For changes to shared code, use `roam preflight <symbol>` to identify
callers, tests and risks worth inspecting before editing.

```bash
roam preflight MyClass
# Output: blast radius, affected tests, complexity, coupling, fitness verdict
```

If you only need files to read:

```bash
roam context MyClass
# Output: definition file + callers + callees with exact line ranges
```

### 3. After Making Changes

```bash
roam diff              # blast radius of uncommitted changes
roam diff --staged     # blast radius of staged changes
roam pr-risk           # risk score (0-100) + suggested reviewers
```

### 4. Debugging

```bash
roam diagnose <symbol>  # root cause ranking by z-score risk
roam trace <A> <B>      # dependency path between two symbols
roam effects <symbol>   # DB writes, network I/O, filesystem, global mutation
```

## Output Modes

- **Default:** Human-readable text (also optimized for LLM consumption)
- **`roam --json <cmd>`:** Structured JSON with consistent envelope
- **`roam --budget N <cmd>`:** Token-capped output (N = max tokens)
- **`roam complexity --select '.symbols[:5]'`:** Project one bounded JSON field without shell parsing (`--select` is repeatable)
- **`roam grep <pattern> -C 5`:** Search source and return bounded live code packets in one call
- **`roam grep <pattern> --whole-symbol --max-packets 3`:** Deduplicate hits into enclosing functions/classes; stale spans fall back safely
- **`roam --sarif <cmd>`:** SARIF 2.1.0 for CI integration

Prefer `--json` when you need to parse output programmatically.
Prefer `--budget 2000` when context window is tight.
Prefer `--select '.summary'` or a bounded list slice when only one envelope section is needed.

## Key Commands Reference

### `roam search <pattern>`
Find symbols by name (regex). Results ranked by PageRank.
```bash
roam search "Auth.*Service"
roam search "handle_request" --kind fn
```

### `roam context <symbol>`
AI-optimized file list with line ranges for reading.
Supports `--task modify|debug|review` for context tuning.
```bash
roam context Flask
roam context myfile:MyFunction    # disambiguate with file prefix
```

### `roam preflight <symbol|file>`
Inspect potential effects before modifying a shared symbol or file.
```bash
roam preflight UserController
roam preflight src/auth/login.py
```

### `roam health`
Composite score (0-100). Use `--gate` for CI (reads `.roam-gates.yml`).
```bash
roam health
roam health --gate               # exit 5 on failure
```

### `roam diff`
Blast radius of uncommitted or committed changes.
```bash
roam diff                       # uncommitted
roam diff --staged              # staged only
roam diff HEAD~3..HEAD          # commit range
```

### `roam algo`
Detect algorithm anti-patterns (23 patterns: O(n^2) loops, N+1 queries,
quadratic string building, etc.) with confidence levels and fix suggestions.
```bash
roam algo
roam algo --confidence high     # high-confidence only
roam algo --task nested-lookup  # specific pattern
```

### `roam impact <symbol>`
Full blast radius using Personalized PageRank.
```bash
roam impact Flask
```

### `roam symbol <name>`
Symbol definition + callers + callees + metrics.
```bash
roam symbol open_db
roam symbol --full open_db      # include source code
```

### `roam affected-tests <symbol|file>`
Trace reverse call graph to find covering tests.
```bash
roam affected-tests UserService
```

### `roam agent-export --write`
Auto-generate agent instructions for the project. Detects CLAUDE.md,
AGENTS.md, .cursor/rules, etc.
```bash
roam agent-export --write
roam agent-export --brief           # compact top-level summary
```

### `roam minimap --update`
Inject/refresh annotated codebase snapshot in CLAUDE.md.
```bash
roam minimap --update           # update sentinel block in CLAUDE.md
```

## Discovering More Commands

This skill covers the most common commands, but roam has 290 commands.
To explore what's available:

```bash
roam --help                 # list all available commands
roam <command> --help       # detailed usage for a specific command
```

For full documentation, examples, and the latest features, see the
[roam-code repository](https://github.com/Cranot/roam-code).

## Find callers and check what a change could affect

Use `roam search <pattern>` to find indexed definitions. If a name is
ambiguous, check the file and definition before following its references.

```bash
roam uses find_symbol
roam affected-tests find_symbol
```

`roam uses` groups direct consumers by relationship, such as calls and
imports. Read the relevant source to confirm which implementation is used.
For a literal string, an unindexed file or a name looked up at runtime,
search the source directly. An empty or partial graph result can miss
consumers. Check the index and search scope before removing code.

`roam affected-tests` suggests tests to inspect. Read their assertions,
run the relevant tests and retain the project's usual CI checks. A test
can reach the code without checking the behavior you plan to change.
