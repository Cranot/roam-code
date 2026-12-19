"""Restore-loss detector — flags silent table loss in replace/restore bodies.

Heuristic detector — false negatives expected, false positives should be rare.

This surfaces the bug class where a single function unconditionally deletes a
set of DB tables and then re-inserts only a subset of them. Any table that is
deleted but never re-inserted in the same function is silent data loss.

The detector is deliberately narrow:

- only literal table names are considered;
- only unconditional ``DELETE FROM <table>`` statements count;
- conditional deletes (``WHERE`` present) are ignored;
- delete-only functions are ignored;
- unresolved/dynamic table names are ignored;
- a function must contain both delete and insert activity to fire.

The goal is precision.  If the code cannot prove the table names statically,
the detector stays silent.
"""

from __future__ import annotations

import ast
import re
import textwrap
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from roam.db.connection import find_project_root
from roam.languages.sql_lang import sqlite_table_uses
from roam.world_model._source_helpers import _read_source
from roam.world_model.side_effects import SideEffectClassification, classify_side_effects

# ---------------------------------------------------------------------------
# Taxonomy
# ---------------------------------------------------------------------------

RESTORE_LOSS_KINDS = ("silent_data_loss",)


@dataclass
class RestoreLossFinding:
    """Per-symbol restore-loss finding."""

    symbol: str
    file: str
    kind: str = "silent_data_loss"
    deleted_tables: list[str] = field(default_factory=list)
    inserted_tables: list[str] = field(default_factory=list)
    lost_tables: list[str] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    confidence: str = "high"
    symbol_id: int = 0
    line_start: int = 0
    line_end: int = 0

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "file": self.file,
            "kind": self.kind,
            "deleted_tables": list(self.deleted_tables),
            "inserted_tables": list(self.inserted_tables),
            "lost_tables": list(self.lost_tables),
            "evidence": dict(self.evidence),
            "confidence": self.confidence,
            "line_start": self.line_start,
            "line_end": self.line_end,
        }


# ---------------------------------------------------------------------------
# SQL extraction helpers
# ---------------------------------------------------------------------------

# Match a method call whose first argument is a quoted SQL string.
_SQL_CALL_RE = re.compile(
    r"""\.\s*(?:execute(?:many)?|executescript)\s*\(\s*
        (?:[rubfRUBF]{0,3})?
        (?P<quote>'''|\"\"\"|'|\")
        (?P<sql>.*?)
        (?P=quote)
    """,
    re.DOTALL | re.VERBOSE,
)

_DELETE_LISTS = {"DELETE_ORDER", "DELETE_TABLES", "TABLES_TO_DELETE", "TABLES_TO_REMOVE"}


def _delete_loop_targets(assignment, loop) -> set[str]:
    """Bind the immediately preceding literal collection to a direct, unconditional DELETE."""
    if not (
        isinstance(assignment, ast.Assign)
        and len(assignment.targets) == 1
        and isinstance(assignment.targets[0], ast.Name)
        and assignment.targets[0].id in _DELETE_LISTS
        and isinstance(assignment.value, (ast.List, ast.Tuple, ast.Set))
        and isinstance(loop.iter, ast.Name)
        and loop.iter.id == assignment.targets[0].id
        and isinstance(loop.target, ast.Name)
        and len(loop.body) == 1
        and isinstance(loop.body[0], ast.Expr)
    ):
        return set()
    call = loop.body[0].value
    if not (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "execute"
        and call.args
        and isinstance(call.args[0], ast.JoinedStr)
    ):
        return set()
    parts = call.args[0].values
    if not (
        len(parts) == 2
        and isinstance(parts[0], ast.Constant)
        and re.fullmatch(r"\s*delete\s+from\s+", parts[0].value, re.I)
        and isinstance(parts[1], ast.FormattedValue)
        and isinstance(parts[1].value, ast.Name)
        and parts[1].value.id == loop.target.id
        and parts[1].conversion == -1
        and parts[1].format_spec is None
    ):
        return set()
    names = set()
    for item in assignment.value.elts:
        if not (
            isinstance(item, ast.Constant)
            and isinstance(item.value, str)
            and re.fullmatch(r"[a-zA-Z_]\w*", item.value, re.ASCII)
        ):
            return set()
        names.add(item.value.lower())
    return names


def _python_sql(body_text: str) -> tuple[list[str], set[str]]:
    """Inspect complete arguments including implicit string concatenation in the current function."""
    try:
        tree = ast.parse(textwrap.dedent(body_text))
    except (SyntaxError, ValueError, RecursionError):
        return [], set()
    body = tree.body
    if len(body) == 1 and isinstance(body[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
        body = body[0].body
    deletes = set()
    for previous, loop in zip(body, body[1:]):
        if isinstance(loop, ast.For):
            deletes.update(_delete_loop_targets(previous, loop))
    literals = []
    pending = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        pending.extend(ast.iter_child_nodes(node))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany", "executescript"}
            and node.args
        ):
            sql = node.args[0]
            if isinstance(sql, ast.Constant) and isinstance(sql.value, str) and "{" not in sql.value:
                literals.append(sql.value)
    return literals, deletes


def _restore_targets(sql_literals: list[str]) -> tuple[set[str], set[str]]:
    """Collect only write targets, never sources of INSERT ... SELECT."""
    deletes, inserts = set(), set()
    for sql in sql_literals:
        for role, name in sqlite_table_uses(sql):
            if role == "delete_all":
                deletes.add(name)
            elif role == "insert":
                inserts.add(name)
    return deletes, inserts


def _classify_one(se: SideEffectClassification, body_text: str) -> RestoreLossFinding | None:
    """Map a single side-effects record + source body to a finding."""
    if "io_write" not in (se.kinds or []):
        return None

    if se.file.endswith((".py", ".pyi")):
        sql_literals, explicit_deletes = _python_sql(body_text)
    else:
        sql_literals = [m["sql"] for m in _SQL_CALL_RE.finditer(body_text) if "{" not in m["sql"]]
        explicit_deletes = set()
    delete_tables, insert_tables = _restore_targets(sql_literals)
    delete_tables.update(explicit_deletes)

    if not delete_tables or not insert_tables:
        return None

    lost_tables = sorted(delete_tables - insert_tables)
    if not lost_tables:
        return None

    evidence = {
        "delete_tables": sorted(delete_tables),
        "insert_tables": sorted(insert_tables),
        "lost_tables": list(lost_tables),
    }

    if explicit_deletes:
        evidence["delete_order"] = True

    return RestoreLossFinding(
        symbol=se.symbol,
        file=se.file,
        deleted_tables=sorted(delete_tables),
        inserted_tables=sorted(insert_tables),
        lost_tables=lost_tables,
        evidence=evidence,
        confidence="high",
        symbol_id=se.symbol_id,
        line_start=se.line_start,
        line_end=se.line_end,
    )


def classify_restore_loss(
    conn,
    symbol_name: Optional[str] = None,
    limit: Optional[int] = None,
    side_effects: Optional[list[SideEffectClassification]] = None,
) -> list[RestoreLossFinding]:
    """Scan symbols and report silent data-loss restore shapes."""
    if side_effects is None:
        side_effects = classify_side_effects(conn, symbol_name=symbol_name, limit=limit)

    try:
        repo_root = find_project_root()
    except OSError as exc:
        warnings.warn(
            f"find_project_root() failed in classify_restore_loss "
            f"({type(exc).__name__}: {exc}); falling back to Path('.')",
            category=RuntimeWarning,
            stacklevel=2,
        )
        repo_root = Path(".")

    by_file: dict[str, list[SideEffectClassification]] = {}
    for se in side_effects:
        by_file.setdefault(se.file, []).append(se)

    out: list[RestoreLossFinding] = []
    for file_path, items in by_file.items():
        text, lines = _read_source(repo_root, file_path)
        if not text or not lines:
            continue
        for se in items:
            ls = se.line_start or 1
            le = se.line_end or ls
            body = "".join(lines[max(0, ls - 1) : le])
            finding = _classify_one(se, body)
            if finding is not None:
                out.append(finding)

    return out


__all__ = [
    "RESTORE_LOSS_KINDS",
    "RestoreLossFinding",
    "classify_restore_loss",
]
