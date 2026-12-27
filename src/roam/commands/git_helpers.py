"""Shared git invocation helpers.

Extracted from cmd_pr_analyze.py and cmd_metrics_push.py — both commands
shell out to ``git`` for the same fingerprint pieces (actor email, origin
URL, HEAD SHA, branch). Centralising avoids drift; mirrors the existing
shared-helper pattern (``codeowners_helpers``, ``changed_files``).

All functions are defensive: any subprocess failure returns the documented
sentinel (`""`, `"<unknown>"`, or `{}`) so the caller can degrade gracefully
without try/except boilerplate.

W586: ``_run_git`` uses binary capture + manual UTF-8 decode (errors=replace)
so Windows shells with non-UTF8 default codepages (cp1252 / cp1253) never
trip the stdlib reader thread on a stray byte. This makes the helper safe
to use on every supported host without text-mode codepage hazards.
"""

from __future__ import annotations

import datetime as _dt
import subprocess

GIT_TIMEOUT_SECONDS = 5


def _run_git(args: list[str]) -> str:
    """Run a git command and return its stripped stdout, or '' on any failure.

    W586: captures stdout in binary mode and manually decodes as UTF-8 with
    ``errors="replace"`` so a Windows codepage mismatch on a stray byte never
    raises ``UnicodeDecodeError`` mid-read. Behaviour for clean ASCII git
    output is byte-stable with the previous text-mode implementation.
    """
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    raw = proc.stdout
    if not raw:
        return ""
    # ``capture_output=True`` without ``text=True`` returns bytes. Tolerate
    # str too because in-tree tests historically monkeypatched
    # ``subprocess.run`` to return ``CompletedProcess(stdout="...")``; the
    # str path keeps those tests green without re-mocking every call site.
    if isinstance(raw, bytes):
        decoded = raw.decode("utf-8", errors="replace")
    else:
        decoded = str(raw)
    return decoded.strip()


def git_actor() -> str:
    """Return ``user.email`` (or ``user.name``) — the invoking actor.

    Returns ``"<unknown>"`` if neither is set, so audit-trail records
    still have a stable string for that field.
    """
    for args in (["git", "config", "user.email"], ["git", "config", "user.name"]):
        out = _run_git(args)
        if out:
            return out
    return "<unknown>"


def strip_url_credentials(url: str) -> str:
    """Remove userinfo from an HTTP(S)/FTP URL, leaving other forms intact.

    CI checkouts commonly embed a token in the origin URL
    (``https://x-access-token:<token>@github.com/owner/repo``). The origin
    is copied into audit trails, reports, SARIF provenance and the
    metrics-push payload, so the credential must be stripped at the point
    the URL is read for display/transmission. SSH forms
    (``git@host:path``, ``ssh://git@host/path``) carry no secret and are
    returned unchanged, as are local paths. Only the authority segment is
    touched: an ``@`` in the path, query or fragment is preserved.
    """
    scheme, sep, rest = url.partition("://")
    if not sep or scheme.lower() not in ("http", "https", "ftp", "ftps"):
        return url
    # Authority ends at the first path/query/fragment delimiter.
    end = len(rest)
    for delimiter in ("/", "?", "#"):
        index = rest.find(delimiter)
        if index != -1:
            end = min(end, index)
    authority, tail = rest[:end], rest[end:]
    if "@" not in authority:
        return url
    host = authority.rpartition("@")[2]
    if not host:
        return url
    return f"{scheme}://{host}{tail}"


def git_origin_url() -> str:
    """Return ``remote.origin.url`` with any embedded credential removed.

    Every caller uses the origin as repo identity for output or
    transmission, never to authenticate, so stripping here protects all
    of them at once.
    """
    return strip_url_credentials(_run_git(["git", "config", "--get", "remote.origin.url"]))


def git_head_sha() -> str:
    """Return ``HEAD``'s full commit SHA or empty string."""
    return _run_git(["git", "rev-parse", "HEAD"])


def git_branch() -> str:
    """Return the current branch name (or ``HEAD`` when detached) or empty string."""
    return _run_git(["git", "rev-parse", "--abbrev-ref", "HEAD"])


def git_metadata() -> dict[str, str]:
    """Return git_sha + git_branch + git_origin in one shot.

    Used by metrics-push and any future command that wants a small
    repo-fingerprint dict. Empty values are omitted so consumers can
    test for presence with ``if "git_sha" in meta``.
    """
    out: dict[str, str] = {}
    sha = git_head_sha()
    if sha:
        out["git_sha"] = sha
    branch = git_branch()
    if branch:
        out["git_branch"] = branch
    origin = git_origin_url()
    if origin:
        out["git_origin"] = origin
    return out


def detect_roam_version() -> str:
    """Return the installed roam-code package version, or ``"unknown"``."""
    try:
        from roam import __version__
    except ImportError:
        return "unknown"
    return str(__version__)


def utc_timestamp() -> str:
    """Return a stable, suffix-Z UTC timestamp (e.g. ``2026-05-06T12:34:56.789012Z``).

    Centralised so audit-trail records stay byte-stable across Python
    versions — ``datetime.isoformat()`` formatting of timezone offsets
    has shifted between 3.10 / 3.11 / 3.12.
    """
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
