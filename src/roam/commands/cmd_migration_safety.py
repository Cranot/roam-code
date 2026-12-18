"""Check database migration files for non-idempotent operations.

Scans migration source files and flags operations that will fail or behave
incorrectly if the migration is run more than once.  This is critical in
projects that maintain dual migration tables (e.g. Laravel apps with
Forge deployments) where a migration can be re-run unexpectedly.

Detection categories:

1. Schema::create without hasTable guard
   - Pattern: Schema::create('x') or Schema::connection(...)->create('x')
     not preceded by an if (!...hasTable) check in the same up() block
   - Confidence: high

2. addColumn / column-type calls without hasColumn guard
   - Pattern: ->addColumn(...) or ->string/integer/uuid/boolean/etc(
     inside a Schema::table() call not guarded by hasColumn
   - Confidence: medium

3. ->index() / ->unique() without pg_indexes (or similar) existence check
   - Pattern: $table->index(...) / $table->unique(...) in a table block
     not surrounded by a pg_indexes lookup
   - Confidence: medium

4. Schema::drop() without dropIfExists
   - Pattern: Schema::drop( (bare drop, NOT dropIfExists)
   - dropColumn without hasColumn guard
   - Confidence: high

5. Missing down() method
   - Migration class with an up() method but no down() method
   - Confidence: low

All detections read the raw PHP source; no PHP parsing is performed —
purely line-based regex analysis.

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because migration-safety findings are heuristic confidence labels
(high/medium/low) on per-location migration patterns — informational only,
not CI-gating verdicts. Unlike cmd_delete_check (CI exit 5 on BREAK-RISK
via W1192), migration-safety is designed for dashboards + post-hoc audits.
Confidence labels are not actionable security/quality gates. See action.yml
_SUPPORTED_SARIF allowlist + W1192 audit memo.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

import click

from roam.capability import roam_capability
from roam.commands.php_source_scan import scan_events
from roam.commands.resolve import ensure_index
from roam.db.connection import find_project_root, open_db
from roam.output._severity import severity_rank
from roam.output.confidence import confidence_level_rank
from roam.output.formatter import json_envelope, to_json

# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------

# Matches Schema::create( or Schema::connection(...)->create(
# The optional group matches either:
#   ::connection(...)->   (connection-chained call)
#   ::                    (direct static call)
_RE_SCHEMA_CREATE = re.compile(
    r"""Schema\s*(?:::\s*connection\s*\([^)]*\)\s*->\s*|::\s*)create\s*\(""",
    re.IGNORECASE,
)

# Matches hasTable( guard in any form
_RE_HAS_TABLE = re.compile(r"""hasTable\s*\(""", re.IGNORECASE)

# Matches Schema::drop( — bare drop (NOT dropIfExists).
# Uses a negative lookahead to exclude dropIfExists, dropColumns, etc.
_RE_SCHEMA_DROP = re.compile(
    r"""Schema\s*(?:::\s*connection\s*\([^)]*\)\s*->\s*|::\s*)drop\s*(?!If)\(""",
    re.IGNORECASE,
)

# Matches Schema::dropIfExists( — this is the safe form
_RE_SCHEMA_DROP_IF_EXISTS = re.compile(
    r"""Schema\s*(?:::\s*connection\s*\([^)]*\)\s*->\s*|::\s*)dropIfExists\s*\(""",
    re.IGNORECASE,
)

# Matches $table->dropColumn(
_RE_DROP_COLUMN = re.compile(r"""\$table\s*->\s*dropColumn\s*\(""", re.IGNORECASE)

# Matches hasColumn( guard
_RE_HAS_COLUMN = re.compile(r"""hasColumn\s*\(""", re.IGNORECASE)

# Matches Schema::table( — alter-table context
_RE_SCHEMA_TABLE = re.compile(
    r"""Schema\s*(?:::\s*connection\s*\([^)]*\)\s*->\s*|::\s*)table\s*\(""",
    re.IGNORECASE,
)

# Blueprint column type methods that add new columns
_RE_COLUMN_DEF = re.compile(
    r"""\$table\s*->\s*(?:"""
    r"""string|integer|bigInteger|unsignedBigInteger|unsignedInteger"""
    r"""|boolean|text|longText|mediumText|json|jsonb|uuid|char"""
    r"""|decimal|float|double|date|dateTime|timestamp|timestamps"""
    r"""|softDeletes|tinyInteger|smallInteger|binary|enum"""
    r"""|addColumn"""
    r""")\s*\(""",
    re.IGNORECASE,
)

# Matches ->index( or ->unique( on Blueprint
_RE_INDEX_DEF = re.compile(r"""\$table\s*->\s*(?:index|unique|primary)\s*\(""", re.IGNORECASE)

# Matches a pg_indexes query (existence check for an index)
_RE_PG_INDEXES = re.compile(r"""pg_indexes""", re.IGNORECASE)

# Also accept indexExists( or hasIndex( as valid guards
_RE_INDEX_EXISTS = re.compile(r"""(?:indexExists|hasIndex|getIndexes)\s*\(""", re.IGNORECASE)

# Raw SQL information_schema queries used as idempotency guards
_RE_INFO_SCHEMA_GUARD = re.compile(
    r"information_schema\s*\.\s*(?:columns|tables|statistics|table_constraints|key_column_usage)",
    re.IGNORECASE,
)

# Matches a down() method definition
_RE_DOWN_METHOD = re.compile(r"""function\s+down\s*\(""", re.IGNORECASE)

# Matches an up() method definition
_RE_UP_METHOD = re.compile(r"""function\s+up\s*\(""", re.IGNORECASE)

# CREATE INDEX (raw SQL) without IF NOT EXISTS
_RE_CREATE_INDEX_RAW = re.compile(
    r"""CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?!IF\s+NOT\s+EXISTS)""",
    re.IGNORECASE,
)

# CREATE INDEX ... IF NOT EXISTS — safe form
_RE_CREATE_INDEX_IF_NOT_EXISTS = re.compile(
    r"""CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS""",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Source reading helpers
# ---------------------------------------------------------------------------


def _read_source(abs_path: Path) -> list[str] | None:
    """Keep unreadable files distinct from readable, empty files."""
    try:
        with open(abs_path, encoding="utf-8", errors="replace") as fh:
            return fh.readlines()
    except OSError:
        return None


def _migration_methods(lines: list[str]) -> tuple[int, int, bool]:
    """Locate the first up() body and check for a down() declaration in PHP code.

    Only match a declaration when its opening parenthesis is a code token.
    Carry the scanner across lines so comments, strings and heredocs cannot
    supply the declaration or disturb the matched body's brace depth.
    """
    state = None
    up_start = up_end = depth = 0
    has_down = False
    for i, line in enumerate(lines, start=1):
        events = []
        state = scan_events(line, state, lambda ch, col, hits=events: hits.append((ch, col)))
        if not up_start or not has_down:
            parens = {col for ch, col in events if ch == "("}
            if not has_down:
                has_down = any(m.end() - 1 in parens for m in _RE_DOWN_METHOD.finditer(line))
            if not up_start:
                declaration = next((m for m in _RE_UP_METHOD.finditer(line) if m.end() - 1 in parens), None)
                if declaration is None:
                    continue
                up_start = i
                events = [(ch, col) for ch, col in events if col >= declaration.end()]
        if not up_end:
            for ch, _ in events:
                if ch == "{":
                    depth += 1
                elif ch == "}" and depth:
                    depth -= 1
                    if not depth:
                        up_end = i
                        break
        if up_end and has_down:
            break
    return up_start, up_end, has_down


def _extract_up_block(lines: list[str]) -> tuple[int, int]:
    """Return one-based up() start/end lines, with zero for each missing boundary."""
    return _migration_methods(lines)[:2]


# ---------------------------------------------------------------------------
# Individual detectors
# ---------------------------------------------------------------------------


def _check_schema_create(lines: list[str], up_start: int, up_end: int) -> list[dict]:
    """Detect Schema::create() without a hasTable guard."""
    findings = []
    if up_start == 0:
        return findings

    up_lines = lines[up_start - 1 : up_end]

    for rel_i, line in enumerate(up_lines):
        if not _RE_SCHEMA_CREATE.search(line):
            continue

        abs_line = up_start + rel_i  # 1-indexed

        # Look at a wider window for guards: 30 lines back AND 30 lines
        # forward. The forward direction is needed for the try/catch
        # idempotency pattern where the catch branch with `already exists`
        # follows the create() call.
        context_start = max(0, rel_i - 30)
        context_end = min(len(up_lines), rel_i + 30)
        context_snippet = "".join(up_lines[context_start:context_end])

        if _RE_HAS_TABLE.search(context_snippet):
            continue  # guarded — OK
        # E4 — recognised Laravel multi-tenant idempotency idiom.
        if _has_try_catch_idempotency(context_snippet):
            continue

        # E4 — anchor table-name extraction after the literal `create(`
        # so chained Schema::connection('X')->create('Y', ...) reports Y
        # (the table) rather than X (the connection arg).
        table_name = _extract_arg(line, after_token="create(")

        findings.append(
            {
                "line": abs_line,
                "confidence": "high",
                "issue": f"Schema::create({table_name!r}) without hasTable guard",
                "fix": (
                    f"Wrap with: if (!Schema::hasTable({table_name!r})) {{ ... }}"
                    if table_name
                    else "Wrap Schema::create() with an if (!Schema::hasTable(...)) check"
                ),
                "category": "create_without_check",
            }
        )

    return findings


def _check_schema_drop(lines: list[str], up_start: int, up_end: int) -> list[dict]:
    """Detect bare Schema::drop() (not dropIfExists)."""
    findings = []
    if up_start == 0:
        return findings

    up_lines = lines[up_start - 1 : up_end]

    for rel_i, line in enumerate(up_lines):
        # Skip lines that contain dropIfExists — they're safe
        if _RE_SCHEMA_DROP_IF_EXISTS.search(line):
            continue
        if not _RE_SCHEMA_DROP.search(line):
            continue

        abs_line = up_start + rel_i
        # E4 — anchor after `drop(` so chained Schema::connection(X)->drop(Y)
        # reports Y, not the connection arg.
        table_name = _extract_arg(line, after_token="drop(")

        findings.append(
            {
                "line": abs_line,
                "confidence": "high",
                "issue": f"Schema::drop({table_name!r}) — unsafe bare drop",
                "fix": f"Use Schema::dropIfExists({table_name!r}) instead",
                "category": "unsafe_drop",
            }
        )

    return findings


def _check_drop_column(lines: list[str], up_start: int, up_end: int) -> list[dict]:
    """Detect dropColumn without hasColumn guard."""
    findings = []
    if up_start == 0:
        return findings

    up_lines = lines[up_start - 1 : up_end]

    for rel_i, line in enumerate(up_lines):
        if not _RE_DROP_COLUMN.search(line):
            continue

        abs_line = up_start + rel_i

        # Look backwards up to 30 lines for a hasColumn guard
        context_start = max(0, rel_i - 30)
        context_snippet = "".join(up_lines[context_start : rel_i + 1])

        if _RE_HAS_COLUMN.search(context_snippet):
            continue
        if _RE_HAS_TABLE.search(context_snippet):
            continue
        if _RE_INFO_SCHEMA_GUARD.search(context_snippet):
            continue

        col_name = _extract_arg(line)

        findings.append(
            {
                "line": abs_line,
                "confidence": "medium",
                "issue": f"dropColumn({col_name!r}) without hasColumn guard",
                "fix": (
                    f"Wrap with: if (Schema::hasColumn($table, {col_name!r})) {{ ... }}"
                    if col_name
                    else "Wrap dropColumn() with an if (Schema::hasColumn(...)) check"
                ),
                "category": "drop_column_without_check",
            }
        )

    return findings


def _check_add_column(lines: list[str], up_start: int, up_end: int) -> list[dict]:
    """Detect column definitions inside Schema::table() without hasColumn guard.

    Strategy: find Schema::table() blocks and check whether each column
    definition inside them is preceded by a hasColumn guard in the same
    containing block or outer if-statement.
    """
    findings = []
    if up_start == 0:
        return findings

    up_lines = lines[up_start - 1 : up_end]

    # Find Schema::table() calls; each opens a closure for altering a table.
    # We detect the surrounding if-block or direct call and see if hasColumn
    # exists in the surrounding context.
    for rel_i, line in enumerate(up_lines):
        if not _RE_COLUMN_DEF.search(line):
            continue

        abs_line = up_start + rel_i

        # We only flag column additions inside a Schema::table() context
        # (altering an existing table).  Skip if this looks like it's inside
        # a Schema::create() block (adding columns to a brand-new table is
        # always safe — the table didn't exist before).
        context_start = max(0, rel_i - 60)
        pre_context = "".join(up_lines[context_start : rel_i + 1])

        if _RE_SCHEMA_CREATE.search(pre_context) and not _RE_SCHEMA_TABLE.search(pre_context):
            continue  # Inside Schema::create() — new table, no guard needed

        if not _RE_SCHEMA_TABLE.search(pre_context):
            continue  # Not inside an alter-table block — skip

        # Check if hasColumn guard appears near this column definition
        if _RE_HAS_COLUMN.search(pre_context):
            continue  # Guarded — OK
        if _RE_HAS_TABLE.search(pre_context):
            continue  # hasTable guard — OK
        if _RE_INFO_SCHEMA_GUARD.search(pre_context):
            continue  # information_schema guard — OK

        col_name = _extract_arg(line)

        findings.append(
            {
                "line": abs_line,
                "confidence": "medium",
                "issue": f"->column({col_name!r}) without hasColumn guard in Schema::table() block",
                "fix": (
                    f"Wrap with: if (!Schema::hasColumn($table, {col_name!r})) {{ ... }}"
                    if col_name
                    else "Wrap column addition with an if (!Schema::hasColumn(...)) check"
                ),
                "category": "add_column_without_check",
            }
        )

    return findings


def _check_index_creation(lines: list[str], up_start: int, up_end: int) -> list[dict]:
    """Detect ->index() / ->unique() and raw CREATE INDEX without existence checks."""
    findings = []
    if up_start == 0:
        return findings

    up_lines = lines[up_start - 1 : up_end]

    for rel_i, line in enumerate(up_lines):
        abs_line = up_start + rel_i

        # --- Raw SQL CREATE INDEX without IF NOT EXISTS ---
        if _RE_CREATE_INDEX_RAW.search(line) and not _RE_CREATE_INDEX_IF_NOT_EXISTS.search(line):
            # Check if the surrounding context has a pg_indexes existence check
            context_start = max(0, rel_i - 40)
            context_snippet = "".join(up_lines[context_start : rel_i + 1])
            if (
                not _RE_PG_INDEXES.search(context_snippet)
                and not _RE_INDEX_EXISTS.search(context_snippet)
                and not _RE_INFO_SCHEMA_GUARD.search(context_snippet)
                and not _RE_HAS_TABLE.search(context_snippet)
            ):
                findings.append(
                    {
                        "line": abs_line,
                        "confidence": "high",
                        "issue": "CREATE INDEX without IF NOT EXISTS",
                        "fix": ("Use 'CREATE INDEX IF NOT EXISTS ...' or check pg_indexes before creating the index"),
                        "category": "index_without_check",
                    }
                )
            continue

        # --- Blueprint $table->index() / ->unique() ---
        if not _RE_INDEX_DEF.search(line):
            continue

        # These are inside Schema::create() — safe, table is brand new
        context_start = max(0, rel_i - 60)
        pre_context = "".join(up_lines[context_start : rel_i + 1])

        if _RE_SCHEMA_CREATE.search(pre_context) and not _RE_SCHEMA_TABLE.search(pre_context):
            continue  # Brand-new table — no guard needed

        # Inside Schema::table() — needs a pg_indexes or hasIndex check
        if not _RE_SCHEMA_TABLE.search(pre_context):
            continue  # Not an alter-table context — skip

        if (
            _RE_PG_INDEXES.search(pre_context)
            or _RE_INDEX_EXISTS.search(pre_context)
            or _RE_INFO_SCHEMA_GUARD.search(pre_context)
            or _RE_HAS_TABLE.search(pre_context)
        ):
            continue  # Has an existence check — OK

        findings.append(
            {
                "line": abs_line,
                "confidence": "medium",
                "issue": "->index() / ->unique() inside Schema::table() without index existence check",
                "fix": (
                    "Check pg_indexes before adding: "
                    "SELECT indexname FROM pg_indexes WHERE indexname = '...' "
                    "and only create if result is empty"
                ),
                "category": "index_without_check",
            }
        )

    return findings


def _check_missing_down(up_line: int, has_down: bool) -> list[dict]:
    """Detect migration class that has up() but no down() method."""
    if up_line and not has_down:
        return [
            {
                "line": up_line,
                "confidence": "low",
                "issue": "Migration has up() but no down() method — cannot rollback",
                "fix": "Add a down() method that reverses the up() operations",
                "category": "missing_down",
            }
        ]
    return []


# ---------------------------------------------------------------------------
# Argument extractor (best-effort — not a PHP parser)
# ---------------------------------------------------------------------------


def _extract_arg(line: str, *, after_token: str | None = None) -> str:
    """Extract the first string argument from a PHP call on this line.

    Handles single and double quotes. Returns empty string if not found. when ``after_token`` is supplied, only consider
    quoted strings that appear *after* that substring on the line. This
    is the canonical fix for the chained form
    ``Schema::connection('payroll')->create('payroll_entity_report_presets', ...)``
    where the bare regex would otherwise grab ``'payroll'`` (the
    connection name) and report the wrong table.
    """
    haystack = line
    if after_token:
        idx = line.find(after_token)
        if idx != -1:
            haystack = line[idx + len(after_token) :]
    m = re.search(r"""['"]([\w.${}/_-]+)['"]""", haystack)
    if m:
        return m.group(1)
    return ""


# try/catch with `already exists` (or PostgreSQL SQLSTATE
# 42P07 / MySQL 1050) is the standard Laravel multi-tenant idempotency
# pattern when re-running a tenant migration. Treat it as a guard.
_RE_TRY_CATCH_IDEMPOTENT = re.compile(
    r"\btry\b.*?\bcatch\b.*?(?:already\s+exists|errorInfo|42P07|1050|getCode\s*\(\s*\)\s*==?\s*['\"]?(?:42P07|1050))",
    re.IGNORECASE | re.DOTALL,
)


def _has_try_catch_idempotency(snippet: str) -> bool:
    """Return True if the snippet wraps a schema op in try/catch with an
    'already exists' branch — a recognised idempotency idiom.
    """
    return bool(_RE_TRY_CATCH_IDEMPOTENT.search(snippet))


# ---------------------------------------------------------------------------
# Main analysis
# ---------------------------------------------------------------------------


@dataclass
class _Coverage:
    """Discovered paths count eligible PHP candidates after archive/vendor exclusions."""

    files_discovered: int = 0
    files_excluded: int = 0
    files_scanned: int = 0
    files_without_up: int = 0
    files_incomplete: int = 0
    files_unreadable: int = 0


def _analyze_file(abs_path: Path, rel_path: str, *, coverage: _Coverage | None = None) -> list[dict]:
    """Run all detectors on a single migration file.

    Returns a list of finding dicts, each with:
      file, line, confidence, issue, fix, category
    """
    lines = _read_source(abs_path)
    if lines is None:
        if coverage is not None:
            coverage.files_unreadable += 1
        return []

    up_start, up_end, has_down = _migration_methods(lines)
    if coverage is not None:
        if not up_start:
            coverage.files_without_up += 1
        elif not up_end:
            coverage.files_incomplete += 1
        else:
            coverage.files_scanned += 1

    all_findings: list[dict] = []

    all_findings.extend(_check_schema_create(lines, up_start, up_end))
    all_findings.extend(_check_schema_drop(lines, up_start, up_end))
    all_findings.extend(_check_drop_column(lines, up_start, up_end))
    all_findings.extend(_check_add_column(lines, up_start, up_end))
    all_findings.extend(_check_index_creation(lines, up_start, up_end))
    all_findings.extend(_check_missing_down(up_start, has_down))

    # Attach file path to every finding
    for f in all_findings:
        f["file"] = rel_path

    return all_findings


def analyze_migration_safety(
    conn, limit: int | None = 50, include_archive: bool = False, *, coverage: _Coverage | None = None
) -> list[dict]:
    """Query the index for migration files and analyze each one.

    Returns a flat list of finding dicts sorted by confidence (high first)
    then by file path. Pass limit=None to count all findings before filtering.
    """
    root = find_project_root()

    # Migration files: path contains 'migration' (case-insensitive), PHP only
    rows = conn.execute(
        "SELECT f.path FROM files f "
        "WHERE LOWER(f.path) LIKE '%migration%' "
        "  AND LOWER(f.path) LIKE '%.php' "
        "ORDER BY f.path"
    ).fetchall()

    findings: list[dict] = []

    for row in rows:
        rel_path = row["path"]
        parts = rel_path.replace("\\", "/").lower().split("/")[:-1]
        if "vendor" in parts or (not include_archive and ("archive" in parts or "archived" in parts)):
            if coverage is not None:
                coverage.files_excluded += 1
            continue

        if coverage is not None:
            coverage.files_discovered += 1
        abs_path = root / rel_path if root else Path(rel_path)
        file_findings = _analyze_file(abs_path, rel_path, coverage=coverage)
        findings.extend(file_findings)

    # Sort: high → medium → low, then by file path, then by line number.
    # W596: canonical confidence-LEVEL rank — negate for high-first sort.
    findings.sort(
        key=lambda f: (
            -confidence_level_rank(f["confidence"], fallback=-1),
            f["file"],
            f["line"],
        )
    )

    return findings[:limit]


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


@roam_capability(
    name="migration-safety",
    category="reports",
    summary="Check migration files for non-idempotent (unsafe if run twice) operations",
    maturity="stable",
    mcp_expose=True,
    mcp_preset=("core",),
    side_effect=False,
    task_required=False,
    destructive=False,
    stale_sensitive=True,
    ai_safe=True,
    requires_index=True,
)
@click.command("migration-safety")
@click.option("--limit", "-n", type=click.IntRange(min=0), default=50, help="Max findings to show")
@click.option(
    "--confidence",
    "confidence_filter",
    default=None,
    # W1005-followup-D: widened from 3-tier {high, medium, low} to the W547
    # canonical 7-tier so agents can pass any of {critical, error, high,
    # warning, medium, low, info} and have the floor compared via
    # ``severity_rank()`` from ``roam.output._severity``. The detector emits
    # only {high, medium, low} (the CVSS 3-tier) but the Choice accepts the
    # full canonical vocabulary so canonical-aware agents can pass any tier.
    # Semantic change: equality → floor (pre-fix kept findings with EXACTLY
    # that confidence; post-fix keeps findings AT OR ABOVE that rank).
    type=click.Choice(
        ["critical", "error", "high", "warning", "medium", "low", "info"],
        case_sensitive=False,
    ),
    help=(
        "Minimum confidence floor. Uses the canonical W547 7-tier ordering "
        "(critical > error == high > warning > medium > low > info). Detector "
        "emits high/medium/low today; canonical aliases rank via the same "
        "severity_rank() comparator."
    ),
)
@click.option(
    "--include-archive",
    "include_archive",
    is_flag=True,
    default=False,
    help="Include archive/ migrations (skipped by default)",
)
@click.pass_context
def migration_safety_cmd(ctx, limit, confidence_filter, include_archive):
    """Check migration files for non-idempotent (unsafe if run twice) operations.

    Checks indexed PHP paths containing "migration" for patterns that may
    fail on a second run. A file counts as scanned when the detector finds
    a complete up() body. The checks are heuristic.
    Unlike ``missing-index`` (which finds queries on unindexed columns) and
    ``n1`` (which detects ORM lazy-load N+1 patterns), this command analyzes
    Laravel migration files for non-idempotent DDL operations that would fail
    if run twice.

    \b
    Detects:
      [high]   Schema::create() without hasTable guard
      [high]   Schema::drop() instead of dropIfExists()
      [high]   CREATE INDEX without IF NOT EXISTS
      [medium] Column additions in Schema::table() without hasColumn check
      [medium] dropColumn() without hasColumn check
      [medium] ->index() / ->unique() in alter-table without existence check
      [low]    Missing down() method (cannot rollback)

    \b
    Examples:
        roam migration-safety                    # Full scan
        roam migration-safety --confidence high  # Only high-severity issues
        roam migration-safety -n 20              # Limit to 20 findings
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    ensure_index()

    coverage = _Coverage()
    with open_db(readonly=True) as conn:
        findings = analyze_migration_safety(conn, limit=None, include_archive=include_archive, coverage=coverage)
    scanned_findings = len(findings)

    # Apply confidence filter — W1005-followup-D: equality → floor via
    # canonical severity_rank(). Detector emits {high, medium, low}; the
    # Click Choice accepts the full W547 7-tier. Floor keeps a finding when
    # ``severity_rank(f.confidence) >= severity_rank(confidence_filter)``.
    if confidence_filter:
        _floor_rank = severity_rank(confidence_filter)
        findings = [f for f in findings if severity_rank(f["confidence"]) >= _floor_rank]

    # Keep the display counts separate from what was detected and filtered.
    matched = len(findings)
    filtered_out = scanned_findings - matched
    truncated = matched > limit
    findings = findings[:limit]

    # Confidence counts
    by_confidence: dict[str, int] = defaultdict(int)
    for f in findings:
        by_confidence[f["confidence"]] += 1

    total = len(findings)
    n_high = by_confidence.get("high", 0)
    n_medium = by_confidence.get("medium", 0)
    n_low = by_confidence.get("low", 0)

    scope = f"{coverage.files_scanned} of {coverage.files_discovered} eligible PHP files scanned"
    if not coverage.files_discovered:
        state = "no_migrations"
        verdict = "No eligible PHP migration files in the index — 0 files scanned"
    elif coverage.files_without_up == coverage.files_discovered:
        state = "no_up_methods"
        verdict = f"No up() methods detected — {scope}"
    elif coverage.files_scanned < coverage.files_discovered:
        state = "incomplete"
        verdict = (
            f"Migration scan incomplete — {scope}, {coverage.files_unreadable} unreadable, "
            f"{coverage.files_without_up} without up(), {coverage.files_incomplete} incomplete up() bodies, "
            f"{matched} matching findings"
        )
    elif not matched and filtered_out:
        state = "filtered_out"
        verdict = f"No findings at or above {confidence_filter} confidence — {filtered_out} filtered out, {scope}"
    else:
        state = "scanned"
        result = (
            f"{matched} migration safety issue{'s' if matched != 1 else ''} found"
            if matched
            else "No migration safety issues found"
        )
        if matched and not truncated:
            result += f" ({n_high} high, {n_medium} medium, {n_low} low)"
        verdict = f"{result} — {scope}"
    if truncated:
        verdict += f", showing {total} of {matched}"

    # --- JSON output ---
    if json_mode:
        click.echo(
            to_json(
                json_envelope(
                    "migration-safety",
                    summary={
                        "verdict": verdict,
                        "state": state,
                        "partial_success": state in {"no_migrations", "no_up_methods", "incomplete"},
                        **asdict(coverage),
                        "scanned_findings": scanned_findings,
                        "filtered_out": filtered_out,
                        "min_confidence": confidence_filter,
                        "total": total,
                        "by_confidence": {"high": n_high, "medium": n_medium, "low": n_low},
                        "truncated": truncated,
                    },
                    agent_contract={"facts": [verdict]},
                    findings=[
                        {
                            "file": f["file"],
                            "line": f["line"],
                            "confidence": f["confidence"],
                            "issue": f["issue"],
                            "fix": f["fix"],
                            "category": f["category"],
                        }
                        for f in findings
                    ],
                )
            )
        )
        return

    # --- Text output ---
    click.echo(f"VERDICT: {verdict}")
    if not findings:
        return

    click.echo()

    # Group findings by file for readable output
    by_file: dict[str, list[dict]] = defaultdict(list)
    for f in findings:
        by_file[f["file"]].append(f)

    for file_path, file_findings in by_file.items():
        # Normalize path separators for display
        display_path = file_path.replace("\\", "/")
        click.echo(display_path)

        for f in file_findings:
            conf = f["confidence"]
            issue = f["issue"]
            fix = f["fix"]
            line = f["line"]

            click.echo(f"  [{conf}]  {issue}  (line {line})")
            click.echo(f"          Fix: {fix}")

        click.echo()

    if truncated:
        click.echo(f"  (showing {limit} of more findings — use --limit to see more)")
