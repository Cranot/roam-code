"""YAML language extractor (regex-only, no tree-sitter).

Targets infrastructure YAML files used by CI/CD tools:

* GitLab CI (.gitlab-ci.yml, *.gitlab-ci.yml, *ci.yml with `stages:`)
* GitHub Actions (.github/workflows/*.yml)
* Generic YAML (any .yml/.yaml not matched by the above — top-level keys only)

Symbols extracted
-----------------
GitLab CI
  - Template anchors (top-level keys starting with ".") → kind "class"
  - Job definitions (non-reserved top-level keys)       → kind "function"
  - Stage names (entries under `stages:`)               → kind "constant"

GitHub Actions
  - Workflow name (``name:`` top-level key)             → kind "module"
  - Job names (keys under ``jobs:``)                    → kind "function"
  - Action steps and reusable workflow calls (``uses: org/repo/.github/workflows/…``) → kind "class"

Generic YAML
  - Top-level mapping keys                 → kind "variable"

References extracted
--------------------
* ``extends: .template`` / ``extends: [.a, .b]``  → kind "inherits"
* ``!reference [job, section]``                    → kind "call"
* ``needs: [job1, job2]``                          → kind "call"  (GitLab)
* ``needs: job`` (scalar)                          → kind "call"  (GitLab)
* GitHub Actions job dependencies and step calls via ``needs:`` and ``uses:``
* ``uses: org/repo/.github/workflows/wf.yml@ref``  → kind "call"  (GitHub Actions)
"""

from __future__ import annotations

import logging
import os
import re

from .base import LanguageExtractor

log = logging.getLogger(__name__)

# -- Reserved GitLab CI top-level keys (not job names) ------------------------
_GITLAB_RESERVED = frozenset(
    {
        "stages",
        "variables",
        "default",
        "workflow",
        "include",
        "image",
        "services",
        "before_script",
        "after_script",
        "cache",
        "artifacts",
        "retry",
        "timeout",
        "interruptible",
        "rules",
        "only",
        "except",
        "when",
        "needs",
        "allow_failure",
        "coverage",
        "pages",
        "release",
        "environment",
        "resource_group",
        "parallel",
        "trigger",
        "extends",
        "inherit",
        "tags",
        "script",
        "hooks",
        "secrets",
        "dast_configuration",
        "pages:deploy",
    }
)

# -- Regex patterns ------------------------------------------------------------

# Top-level key: must start at column 0.
# Allow colons inside the key (e.g. GitLab job names like "test:unit:").
# The lazy quantifier stops at the LAST "colon followed by space/EOL" pair.
_RE_TOP_KEY = re.compile(r"^([A-Za-z0-9_./-][^#\n]*?)\s*:\s*(?:#[^\n]*)?$")

# Stage list entry (inside stages: block): "  - stage_name"
_RE_STAGE_ENTRY = re.compile(r"^\s+-\s+([A-Za-z0-9_-]+)\s*$")

# extends: .template  or  extends: [.a, .b]
_RE_EXTENDS_SCALAR = re.compile(r"extends\s*:\s*([.\w-]+)")
_RE_EXTENDS_LIST = re.compile(r"extends\s*:\s*\[([^\]]+)\]")
_RE_EXTENDS_MULTILINE_ITEM = re.compile(r"^\s+-\s+([.\w-]+)\s*$")

# !reference [job, section]
_RE_REFERENCE = re.compile(r"!reference\s+\[([^\]]+)\]")

# needs: job  or  needs: [j1, j2]
# Job names can contain colons (e.g. GitLab "test:unit")
_RE_NEEDS_SCALAR = re.compile(r"^\s+needs\s*:\s*([A-Za-z0-9_/:-]+)\s*$")
_RE_NEEDS_LIST = re.compile(r"^\s+needs\s*:\s*\[([^\]]+)\]")
_RE_NEEDS_ITEM = re.compile(r"^\s+-\s+(?:job\s*:\s*)?([A-Za-z0-9_/:-]+)\s*$")

# CI settings often carry an inline annotation after a pinned action. Keep
# literal '#' inside a quoted scalar and '#' without a separating space.
_RE_MAPPING = re.compile(r"""^("[^"]+"|'[^']+'|[\w./-][^#]*?):(?:\s+(.*)|$)""")
_RE_JOB_ID = re.compile(r"[\w-]+")
_RE_QUOTED = re.compile(r"""^('(?:''|[^'])*'|"(?:\\.|[^"\\])*")\s*(?:#.*)?$""")


def _mapping(text: str) -> tuple[str, str]:
    """Read one block-style key and the raw value, without decoding YAML tags."""
    m = _RE_MAPPING.match(text)
    if not m or text.startswith("- "):
        return "", ""
    return m[1].strip().strip("'\""), (m[2] or "").strip()


def _scalar(text: str) -> str:
    if not text or text.startswith("#"):
        return ""
    if text.startswith(("'", '"')):
        match = _RE_QUOTED.fullmatch(text)
        if not match:
            return ""
        raw = match[1]
        return raw[1:-1].replace("''", "'") if raw.startswith("'") else raw[1:-1]
    return re.split(r"\s+#", text, maxsplit=1)[0].rstrip()


def _detect_yaml_flavor(lines: list[str]) -> str:
    """Only direct top-level keys identify a CI file."""
    keys = set()
    for line in lines:
        if not line or line[0].isspace() or line.startswith("#"):
            continue
        key, value = _mapping(line)
        if key in ("on", "stages") or (key == "jobs" and not _scalar(value)):
            keys.add(key)
            if "on" in keys and "jobs" in keys:
                return "github"
    return "gitlab" if "stages" in keys else "generic"


def _github_jobs(lines: list[str]):
    """Group each job with its indented lines. Comments never close a job."""
    in_jobs = False
    job = ""
    start = 0
    job_indent = None
    body = []
    for line, raw in enumerate(lines, 1):
        text = raw.lstrip()
        if not text or text.startswith("#"):
            continue
        indent = len(raw) - len(text)
        if not indent:
            if job:
                yield job, start, body
                job = ""
            in_jobs = _mapping(text)[0] == "jobs"
            job_indent = None
        elif in_jobs:
            if job_indent is None:
                job_indent = indent
            if indent == job_indent:
                if job:
                    yield job, start, body
                name, _ = _mapping(text)
                job = name if _RE_JOB_ID.fullmatch(name) else ""
                start, body = line, []
            elif job and indent > job_indent:
                body.append((line, indent, text))
    if job:
        yield job, start, body


def _github_calls(body: list[tuple[int, int, str]]):
    """Recognize only job.needs, job.uses and job.steps[].uses.

    A deeper field in a step input, matrix or embedded command is data.
    YAML permits the dashes of a block sequence to align with the field.
    """
    if not body:
        return
    field_indent = body[0][1]
    field = ""
    item_indent = step_indent = None
    for line, indent, text in body:
        item = text == "-" or text.startswith("- ")
        if indent == field_indent and not item:
            field, raw = _mapping(text)
            item_indent = step_indent = None
            value = _scalar(raw)
            if field == "uses" and value:
                yield "uses", value, line
            elif field == "needs" and value:
                values = value[1:-1].split(",") if value.startswith("[") and value.endswith("]") else [value]
                for part in values:
                    target = _scalar(part.strip())
                    if _RE_JOB_ID.fullmatch(target):
                        yield "needs", target, line
            continue
        if field not in ("steps", "needs"):
            continue
        if item:
            if item_indent is None:
                item_indent = indent
            if indent != item_indent:
                continue
            rest = text[1:].lstrip()
            step_indent = indent + len(text) - len(rest) if rest and not rest.startswith("#") else None
            text = rest
            if field == "needs":
                target = _scalar(text)
                if _RE_JOB_ID.fullmatch(target):
                    yield "needs", target, line
                continue
        elif field != "steps" or item_indent is None or indent <= item_indent:
            continue
        elif step_indent is None:
            step_indent = indent
        elif indent != step_indent:
            continue
        key, raw = _mapping(text)
        if key == "uses" and (target := _scalar(raw)):
            yield "uses", target, line


def _line_number(lines: list[str], idx: int) -> int:
    """Convert 0-based list index to 1-based line number."""
    return idx + 1


class YamlExtractor(LanguageExtractor):
    """Regex-only extractor for CI/infrastructure YAML files."""

    VERSION = "1.1.0"

    @property
    def language_name(self) -> str:
        return "yaml"

    @property
    def file_extensions(self) -> list[str]:
        return [".yml", ".yaml"]

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def extract_symbols(self, tree, source: bytes, file_path: str) -> list[dict]:
        # `errors="replace"` cannot raise — every undecodable byte maps to
        # U+FFFD. Earlier `try/except Exception: return []` here was a W907
        # false-hedge; surface real (non-decode) errors instead of silently
        # dropping the whole file.
        text = source.decode("utf-8-sig", errors="replace")
        lines = text.splitlines()
        flavor = _detect_yaml_flavor(lines)

        if flavor == "gitlab":
            return self._gitlab_symbols(lines, file_path)
        if flavor == "github":
            return self._github_symbols(lines, file_path)
        return self._generic_symbols(lines, file_path)

    def extract_references(self, tree, source: bytes, file_path: str) -> list[dict]:
        # See extract_symbols for rationale (W907 false-hedge cleanup).
        text = source.decode("utf-8-sig", errors="replace")
        lines = text.splitlines()
        flavor = _detect_yaml_flavor(lines)

        if flavor == "gitlab":
            return self._gitlab_refs(lines, file_path)
        if flavor == "github":
            return self._github_refs(lines, file_path)
        return []

    def _preserve_ci_declaration_symbol(
        self,
        symbols: list[dict],
        *,
        name: str,
        kind: str,
        line: int,
        signature: str,
        is_exported: bool = True,
    ) -> None:
        """Preserve one YAML CI declaration line as one indexed symbol."""
        symbols.append(
            self._make_symbol(
                name=name,
                kind=kind,
                line_start=line,
                line_end=line,
                signature=signature,
                visibility="public",
                is_exported=is_exported,
            )
        )

    # ------------------------------------------------------------------
    # GitLab CI
    # ------------------------------------------------------------------

    def _gitlab_symbols(self, lines: list[str], file_path: str) -> list[dict]:
        symbols: list[dict] = []
        in_stages = False

        for idx, line in enumerate(lines):
            ln = _line_number(lines, idx)

            # Detect `stages:` block start
            if line.rstrip() == "stages:":
                in_stages = True
                continue
            # Stage entries
            if in_stages:
                m = _RE_STAGE_ENTRY.match(line)
                if m:
                    self._preserve_ci_declaration_symbol(
                        symbols,
                        name=m.group(1),
                        kind="constant",
                        line=ln,
                        signature=f"stage: {m.group(1)}",
                    )
                    continue
                # End of stage list when we hit a non-list, non-empty line at col 0
                if line and not line[0].isspace():
                    in_stages = False

            m = _RE_TOP_KEY.match(line)
            if not m:
                continue
            key = m.group(1).strip()
            if key.lower() in _GITLAB_RESERVED:
                continue
            if key.startswith("."):
                # Template anchor
                self._preserve_ci_declaration_symbol(
                    symbols,
                    name=key,
                    kind="class",
                    line=ln,
                    signature=f"template: {key}",
                )
            else:
                # Job definition
                self._preserve_ci_declaration_symbol(
                    symbols,
                    name=key,
                    kind="function",
                    line=ln,
                    signature=f"job: {key}",
                )

        return symbols

    def _gitlab_refs(self, lines: list[str], file_path: str) -> list[dict]:
        refs: list[dict] = []
        current_job: str | None = None
        in_extends_list = False
        in_needs_list = False

        for idx, line in enumerate(lines):
            ln = _line_number(lines, idx)

            # Track current job (top-level non-reserved key)
            m = _RE_TOP_KEY.match(line)
            if m:
                key = m.group(1).strip()
                if key.lower() not in _GITLAB_RESERVED and not key.startswith("."):
                    current_job = key
                in_extends_list = False
                in_needs_list = False

            in_extends_list = self._collect_extends_refs(line, ln, current_job, refs, in_extends_list)
            self._collect_reference_refs(line, ln, current_job, refs)
            in_needs_list = self._collect_needs_refs(line, ln, current_job, refs, in_needs_list)

        return refs

    def _collect_extends_refs(
        self,
        line: str,
        ln: int,
        current_job: str | None,
        refs: list[dict],
        in_extends_list: bool,
    ) -> bool:
        """Extract `extends:` references (scalar, inline list, multiline list)."""
        # extends: .template  (scalar)
        m = _RE_EXTENDS_SCALAR.search(line)
        if m and "[" not in line:
            refs.append(
                self._make_reference(
                    target_name=m.group(1),
                    kind="inherits",
                    line=ln,
                    source_name=current_job,
                )
            )

        # extends: [.a, .b]
        m = _RE_EXTENDS_LIST.search(line)
        if m:
            for item in m.group(1).split(","):
                t = item.strip().strip("'\"")
                if t:
                    refs.append(
                        self._make_reference(
                            target_name=t,
                            kind="inherits",
                            line=ln,
                            source_name=current_job,
                        )
                    )

        # extends: followed by multiline list
        if re.search(r"^\s+extends\s*:\s*$", line):
            return True
        if in_extends_list:
            m = _RE_EXTENDS_MULTILINE_ITEM.match(line)
            if m:
                refs.append(
                    self._make_reference(
                        target_name=m.group(1),
                        kind="inherits",
                        line=ln,
                        source_name=current_job,
                    )
                )
            elif line and not line[0].isspace():
                return False
        return in_extends_list

    def _collect_reference_refs(
        self,
        line: str,
        ln: int,
        current_job: str | None,
        refs: list[dict],
    ) -> None:
        """Extract `!reference [job, section]` call references."""
        for m in _RE_REFERENCE.finditer(line):
            parts = [p.strip() for p in m.group(1).split(",")]
            if parts:
                refs.append(
                    self._make_reference(
                        target_name=parts[0],
                        kind="call",
                        line=ln,
                        source_name=current_job,
                    )
                )

    def _collect_needs_refs(
        self,
        line: str,
        ln: int,
        current_job: str | None,
        refs: list[dict],
        in_needs_list: bool,
    ) -> bool:
        """Extract `needs:` references (scalar, inline list, multiline list)."""
        # needs: job  (scalar)
        m = _RE_NEEDS_SCALAR.match(line)
        if m:
            refs.append(
                self._make_reference(
                    target_name=m.group(1),
                    kind="call",
                    line=ln,
                    source_name=current_job,
                )
            )

        # needs: [j1, j2]
        m = _RE_NEEDS_LIST.match(line)
        if m:
            for item in m.group(1).split(","):
                t = item.strip().strip("'\"")
                if t:
                    refs.append(
                        self._make_reference(
                            target_name=t,
                            kind="call",
                            line=ln,
                            source_name=current_job,
                        )
                    )
            return False

        # needs: followed by multiline list
        if re.match(r"^\s+needs\s*:\s*$", line):
            return True
        if in_needs_list:
            m = _RE_NEEDS_ITEM.match(line)
            if m:
                refs.append(
                    self._make_reference(
                        target_name=m.group(1),
                        kind="call",
                        line=ln,
                        source_name=current_job,
                    )
                )
            elif line and not line[0].isspace():
                return False
        return in_needs_list

    # ------------------------------------------------------------------
    # GitHub Actions
    # ------------------------------------------------------------------

    def _github_symbols(self, lines: list[str], file_path: str) -> list[dict]:
        symbols = []
        for ln, line in enumerate(lines, 1):
            if line and not line[0].isspace():
                key, raw = _mapping(line)
                if key == "name" and (name := _scalar(raw)):
                    self._preserve_ci_declaration_symbol(
                        symbols, name=name, kind="module", line=ln, signature=f"workflow: {name}"
                    )

        for job, ln, body in _github_jobs(lines):
            # The resolver requires the source job to contain each reference
            # line. A one-line declaration collapses all needs onto the module.
            symbols.append(
                self._make_symbol(
                    name=job,
                    qualified_name=f"jobs.{job}",
                    kind="function",
                    line_start=ln,
                    line_end=body[-1][0] if body else ln,
                    signature=f"job: {job}",
                    visibility="public",
                    is_exported=True,
                )
            )
            for field, target, line in _github_calls(body):
                if field != "uses":
                    continue
                action_name = os.path.splitext(target.split("@")[0].split("/")[-1])[0]
                if action_name:
                    self._preserve_ci_declaration_symbol(
                        symbols,
                        name=action_name,
                        kind="class",
                        line=line,
                        signature=f"uses: {target}",
                        is_exported=False,
                    )
        return symbols

    def _github_refs(self, lines: list[str], file_path: str) -> list[dict]:
        return [
            self._make_reference(target_name=target, kind="call", line=line, source_name=job)
            for job, _, body in _github_jobs(lines)
            for _, target, line in _github_calls(body)
        ]

    # ------------------------------------------------------------------
    # Generic YAML (fallback)
    # ------------------------------------------------------------------

    def _generic_symbols(self, lines: list[str], file_path: str) -> list[dict]:
        symbols: list[dict] = []
        for idx, line in enumerate(lines):
            key, _ = _mapping(line)
            if not key:
                continue
            symbols.append(
                self._make_symbol(
                    name=key,
                    kind="variable",
                    line_start=_line_number(lines, idx),
                    line_end=_line_number(lines, idx),
                    signature=f"{key}:",
                    visibility="public",
                    is_exported=True,
                )
            )
        return symbols
