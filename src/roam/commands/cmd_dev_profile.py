"""Analyze developer commit patterns and behavioral metrics for PR risk scoring.

Output formats: text (default), ``--json``. SARIF is deliberately NOT
emitted because dev-profile outputs are invocation-scoped per-author
commit-behavior aggregates (burst frequency, time-of-day distribution,
file-touch breadth) — not per-location code violations. See action.yml
_SUPPORTED_SARIF allowlist + W1175-RESEARCH propagation plan +
W1224-audit memo.
"""

from __future__ import annotations

import os
import subprocess
from collections import Counter, defaultdict
from datetime import datetime, timezone

import click

from roam.capability import roam_capability
from roam.db.connection import find_project_root
from roam.graph.stats import gini_coefficient
from roam.output.formatter import format_table, json_envelope, to_json


def detect_bursts(timestamps: list[int], window_seconds: int = 3600) -> dict:
    """Detect unusually high commit frequency in short time windows.

    Returns a dict with:
    - max_in_window: the maximum number of commits in any single window
    - avg_per_window: average commits across all windows where work occurred
    - burst_score: ratio of max_in_window to avg_per_window (1.0 = no bursts)
    - burst_windows: first qualifying start and count per aligned bucket, capped at ten

    Both endpoints are included. A zero width counts coincident timestamps.
    Negative widths yield empty windows.
    """
    if not timestamps:
        return {"max_in_window": 0, "avg_per_window": 0.0, "burst_score": 1.0, "burst_windows": []}

    sorted_ts = sorted(timestamps)

    # Each start contributes once per commit at that timestamp. Advancing
    # the lower bound per item would silently undercount duplicate starts.
    left = right = total = max_in_window = 0
    burst_windows = []
    previous_bucket = None
    size = len(sorted_ts)
    while left < size:
        ts = sorted_ts[left]
        stop = left + 1
        while stop < size and sorted_ts[stop] == ts:
            stop += 1
        end = ts + window_seconds
        while right < size and sorted_ts[right] <= end:
            right += 1
        count = max(0, right - left)
        total += count * (stop - left)
        max_in_window = max(max_in_window, count)
        if count > 2 and len(burst_windows) < 10:
            # At width zero only simultaneous commits share a window.
            bucket = ts // window_seconds if window_seconds else ts
            if bucket != previous_bucket:
                burst_windows.append({"window_start": ts, "commit_count": count})
                previous_bucket = bucket
        left = stop

    avg_per_window = total / size
    burst_score = max_in_window / avg_per_window if avg_per_window > 0 else 1.0

    return {
        "max_in_window": max_in_window,
        "avg_per_window": round(avg_per_window, 2),
        "burst_score": round(burst_score, 2),
        "burst_windows": burst_windows,
    }


def detect_sessions(timestamps: list[int], gap_seconds: int = 1800) -> dict:
    """Detect coding sessions: groups of commits separated by < gap_seconds.

    Returns a dict with:
    - session_count: total number of sessions
    - avg_session_length_minutes: average session duration
    - avg_commits_per_session: average number of commits per session
    - max_session_length_minutes: longest session
    """
    if not timestamps:
        return {
            "session_count": 0,
            "avg_session_length_minutes": 0.0,
            "avg_commits_per_session": 0.0,
            "max_session_length_minutes": 0.0,
        }

    sorted_ts = sorted(timestamps)
    sessions: list[list[int]] = []
    current_session = [sorted_ts[0]]

    for ts in sorted_ts[1:]:
        if ts - current_session[-1] <= gap_seconds:
            current_session.append(ts)
        else:
            sessions.append(current_session)
            current_session = [ts]
    sessions.append(current_session)

    session_lengths = [(s[-1] - s[0]) / 60.0 for s in sessions if len(s) > 1]
    commits_per_session = [len(s) for s in sessions]

    return {
        "session_count": len(sessions),
        "avg_session_length_minutes": (
            round(sum(session_lengths) / len(session_lengths), 1) if session_lengths else 0.0
        ),
        "avg_commits_per_session": round(sum(commits_per_session) / len(commits_per_session), 1)
        if commits_per_session
        else 0.0,
        "max_session_length_minutes": (round(max(session_lengths), 1) if session_lengths else 0.0),
    }


def hour_distribution(timestamps: list[int]) -> list[int]:
    """Return 24-element list counting commits per hour-of-day (UTC)."""
    hist = [0] * 24
    for ts in timestamps:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        hist[dt.hour] += 1
    return hist


def day_distribution(timestamps: list[int]) -> list[int]:
    """Return 7-element list counting commits per weekday (Mon=0, Sun=6)."""
    hist = [0] * 7
    for ts in timestamps:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        hist[dt.weekday()] += 1
    return hist


def risk_score(
    late_night_pct: float,
    weekend_pct: float,
    scatter_gini: float,
    burst_score: float,
) -> int:
    """Compute a 0-100 behavioral risk modifier.

    Higher values indicate patterns correlated with higher PR risk:
    - Late-night commits (higher error rates)
    - Weekend commits (reduced review availability)
    - High change scatter (broad, unfocused changes)
    - Burst coding (rapid-fire commits without reflection)
    """
    score = 0.0
    score += late_night_pct * 0.30  # 30% weight
    score += weekend_pct * 0.20  # 20% weight
    score += scatter_gini * 100 * 0.30  # 30% weight
    # burst_score: 1.0 = normal, higher = more bursty; cap at 5x
    normalized_burst = min((burst_score - 1.0) / 4.0, 1.0) if burst_score > 1.0 else 0.0
    score += normalized_burst * 100 * 0.20  # 20% weight
    return min(100, int(round(score)))


# ---------------------------------------------------------------------------
# Git log parsing
# ---------------------------------------------------------------------------


def _run_git_log(days: int, root: str) -> str | None:
    """Run git log and return raw output, or None on failure."""
    try:
        result = subprocess.run(
            [
                "git",
                "log",
                "--format=%H|%ae|%aI|%s",
                "--numstat",
                f"--since={days} days ago",
            ],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if result.returncode != 0:
            return None
        return result.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None


def _try_parse_header(line: str) -> dict | None:
    """Return a new commit dict when ``line`` is a ``HASH|EMAIL|ISO8601|subject`` header.

    Returns None for any non-header line (numstat rows, blank lines, etc).
    """
    # A numeric first digit is valid in a Git object ID. Only the fields
    # before the free-form subject must be free of numstat tabs.
    if "|" not in line:
        return None
    parts = line.split("|", 3)
    if len(parts) < 3 or any("\t" in field for field in parts[:3]):
        return None
    hash_candidate = parts[0].strip()
    # Git can print abbreviated IDs or full IDs up to 64 hexadecimal digits.
    if not 7 <= len(hash_candidate) <= 64:
        return None
    if not all(c in "0123456789abcdefABCDEF" for c in hash_candidate):
        return None
    return {
        "hash": hash_candidate,
        "author_email": parts[1].strip().lower(),
        "timestamp": _parse_iso8601(parts[2].strip()),
        "subject": parts[3].strip() if len(parts) > 3 else "",
        "files": [],
        "lines_added": 0,
        "lines_removed": 0,
    }


def _apply_numstat(current: dict, line: str) -> None:
    """Parse one ``added\\tremoved\\tfilepath`` numstat row into ``current``."""
    if "\t" not in line:
        return
    parts = line.split("\t", 2)
    if len(parts) != 3:
        return
    added_str, removed_str, filepath = parts
    try:
        added = int(added_str) if added_str != "-" else 0
        removed = int(removed_str) if removed_str != "-" else 0
    except ValueError:
        added, removed = 0, 0
    current["files"].append(filepath.strip())
    current["lines_added"] += added
    current["lines_removed"] += removed


def parse_git_log(raw: str) -> list[dict]:
    """Parse git log --format=... --numstat output into a list of commit dicts.

    Each commit dict has:
    - hash: str
    - author_email: str
    - timestamp: int (epoch seconds)
    - subject: str
    - files: list of file paths touched
    - lines_added: int
    - lines_removed: int
    """
    commits: list[dict] = []
    current: dict | None = None

    for raw_line in raw.splitlines():
        line = raw_line.rstrip()
        header = _try_parse_header(line)
        if header is not None:
            if current is not None:
                commits.append(current)
            current = header
            continue
        if current is not None:
            _apply_numstat(current, line)

    if current is not None:
        commits.append(current)

    return commits


def _parse_iso8601(s: str) -> int:
    """Parse an ISO 8601 timestamp to epoch seconds. Returns 0 on failure."""
    try:
        # Python 3.11+ supports %z with colon offset; older versions need strip
        s_clean = s.replace("Z", "+00:00")
        # Handle offsets like +05:30 — fromisoformat works in 3.7+
        dt = datetime.fromisoformat(s_clean)
        return int(dt.timestamp())
    except ValueError:
        return 0


# ---------------------------------------------------------------------------
# Per-author profile computation
# ---------------------------------------------------------------------------


def _top_dirs(files: list[str], top_n: int = 5) -> list[dict]:
    """Count files per top-level directory and return top N."""
    dir_counts: Counter = Counter()
    for f in files:
        f = f.replace("\\", "/")
        slash = f.find("/")
        top_dir = f[:slash] if slash != -1 else "."
        dir_counts[top_dir] += 1
    return [{"directory": d, "file_count": c} for d, c in dir_counts.most_common(top_n)]


def build_author_profile(
    author_email: str,
    commits: list[dict],
) -> dict:
    """Build a behavioral profile for a single author from their commits."""
    if not commits:
        return {
            "author": author_email,
            "commit_count": 0,
            "risk_score": 0,
            "verdict": "no commits",
        }

    timestamps = [c["timestamp"] for c in commits if c["timestamp"]]
    all_files = [f for c in commits for f in c["files"]]
    file_counts = Counter(all_files)

    # File change distribution for Gini
    file_change_values = list(file_counts.values()) if file_counts else [0]
    scatter_gini = round(gini_coefficient(file_change_values), 4)

    # Hour/day distributions
    hour_hist = hour_distribution(timestamps)
    day_hist = day_distribution(timestamps)

    # Late-night = 22:00-05:00 UTC
    late_night_commits = sum(hour_hist[h] for h in list(range(22, 24)) + list(range(0, 6)))
    late_night_pct = round(late_night_commits * 100 / len(timestamps) if timestamps else 0.0, 1)

    # Weekend = Saturday (5) + Sunday (6)
    weekend_commits = day_hist[5] + day_hist[6]
    weekend_pct = round(weekend_commits * 100 / len(timestamps) if timestamps else 0.0, 1)

    # Burst detection
    bursts = detect_bursts(timestamps)

    # Session patterns
    sessions = detect_sessions(timestamps)

    # Top directories
    top_directories = _top_dirs(all_files)

    # Average files per commit
    files_per_commit = round(sum(len(c["files"]) for c in commits) / len(commits), 1)

    # Risk score
    rscore = risk_score(
        late_night_pct,
        weekend_pct,
        scatter_gini,
        bursts["burst_score"],
    )

    # Risk indicators
    risk_indicators: list[str] = []
    if late_night_pct > 25:
        risk_indicators.append(f"high late-night commit rate ({late_night_pct}%)")
    if weekend_pct > 30:
        risk_indicators.append(f"high weekend commit rate ({weekend_pct}%)")
    if scatter_gini > 0.7:
        risk_indicators.append(f"high change scatter (Gini={scatter_gini})")
    if bursts["burst_score"] > 3.0:
        risk_indicators.append(f"burst coding detected (score={bursts['burst_score']})")

    return {
        "author": author_email,
        "commit_count": len(commits),
        "files_touched": len(file_counts),
        "avg_files_per_commit": files_per_commit,
        "hour_distribution": hour_hist,
        "day_distribution": day_hist,
        "late_night_pct": late_night_pct,
        "weekend_pct": weekend_pct,
        "scatter_gini": scatter_gini,
        "bursts": bursts,
        "sessions": sessions,
        "top_directories": top_directories,
        "risk_score": rscore,
        "risk_indicators": risk_indicators,
    }


# ---------------------------------------------------------------------------
# CLI command
# ---------------------------------------------------------------------------


@roam_capability(
    name="dev-profile",
    category="reports",
    summary="Analyze developer commit patterns and behavioral metrics",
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
@click.command("dev-profile")
@click.argument("author", required=False)
@click.option("--days", default=90, show_default=True, help="Lookback window in days.")
@click.option("--limit", default=20, show_default=True, help="Max authors to show.")
@click.pass_context
def dev_profile(ctx, author, days, limit):
    """Analyze developer commit patterns and behavioral metrics.

    Produces per-developer behavioral metrics useful for PR risk scoring:
    commit time patterns (late-night %), change scatter (Gini coefficient),
    burst detection, session patterns, and top file directories.

    With no AUTHOR argument, profiles all active developers.
    With an AUTHOR (email or substring), profiles only that developer.

    Unlike ``ai-ratio`` (which estimates codebase-wide AI authorship from commit
    history) and ``pr-risk`` (which scores a specific PR), this command profiles
    an individual developer's commit patterns -- session timing, burst behavior,
    and file-change distribution -- for behavioral risk assessment.
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False

    # Find project root (best-effort)
    try:
        root = str(find_project_root())
    except OSError:
        root = os.getcwd()

    raw = _run_git_log(days, root)

    if raw is None:
        verdict = "no git history found"
        if json_mode:
            click.echo(
                to_json(
                    json_envelope(
                        "dev-profile",
                        summary={"verdict": verdict, "author_count": 0, "total_commits": 0, "days": days},
                        profiles=[],
                    )
                )
            )
            return
        click.echo(f"VERDICT: {verdict}")
        return

    all_commits = parse_git_log(raw)

    if not all_commits:
        verdict = f"no commits in the last {days} days"
        if json_mode:
            click.echo(
                to_json(
                    json_envelope(
                        "dev-profile",
                        summary={"verdict": verdict, "author_count": 0, "total_commits": 0, "days": days},
                        profiles=[],
                    )
                )
            )
            return
        click.echo(f"VERDICT: {verdict}")
        return

    # Group commits by author
    by_author: dict[str, list[dict]] = defaultdict(list)
    for commit in all_commits:
        by_author[commit["author_email"]].append(commit)

    # Filter to requested author if specified
    if author:
        author_lower = author.lower()
        matching = {email: commits for email, commits in by_author.items() if author_lower in email}
        if not matching:
            verdict = f"no commits found for author matching '{author}'"
            if json_mode:
                click.echo(
                    to_json(
                        json_envelope(
                            "dev-profile",
                            summary={
                                "verdict": verdict,
                                "author_count": 0,
                                "total_commits": 0,
                                "days": days,
                                "filter": author,
                            },
                            profiles=[],
                        )
                    )
                )
                return
            click.echo(f"VERDICT: {verdict}")
            return
        by_author = matching

    # Build profiles
    profiles = []
    for email, commits in sorted(by_author.items(), key=lambda x: len(x[1]), reverse=True)[:limit]:
        profile = build_author_profile(email, commits)
        profiles.append(profile)

    # Sort profiles by risk_score descending
    profiles.sort(key=lambda p: p["risk_score"], reverse=True)

    # Summary statistics
    total_commits = sum(p["commit_count"] for p in profiles)
    highest_risk = profiles[0] if profiles else None
    authors_with_risk = sum(1 for p in profiles if p["risk_score"] > 50)

    if highest_risk and highest_risk["risk_score"] >= 70:
        verdict = (
            f"{len(profiles)} developer(s) profiled — "
            f"{highest_risk['author']} is highest risk (score={highest_risk['risk_score']})"
        )
    elif authors_with_risk:
        verdict = f"{len(profiles)} developer(s) profiled — {authors_with_risk} with elevated behavioral risk score"
    else:
        verdict = f"{len(profiles)} developer(s) profiled over {days} days — no elevated behavioral risk detected"

    # --- JSON output ---
    if json_mode:
        click.echo(
            to_json(
                json_envelope(
                    "dev-profile",
                    summary={
                        "verdict": verdict,
                        "author_count": len(profiles),
                        "total_commits": total_commits,
                        "days": days,
                        "highest_risk_author": highest_risk["author"] if highest_risk else None,
                        "highest_risk_score": highest_risk["risk_score"] if highest_risk else 0,
                        "authors_with_elevated_risk": authors_with_risk,
                    },
                    profiles=profiles,
                )
            )
        )
        return

    # --- Text output ---
    click.echo(f"VERDICT: {verdict}")
    click.echo()
    click.echo(f"  Lookback: {days} days  |  Authors: {len(profiles)}  |  Total commits: {total_commits}")
    click.echo()

    # Table of profiles
    if profiles:
        tbl_rows = []
        for p in profiles:
            indicators = "; ".join(p["risk_indicators"][:2]) if p["risk_indicators"] else "none"
            tbl_rows.append(
                [
                    p["author"],
                    str(p["commit_count"]),
                    f"{p['late_night_pct']}%",
                    f"{p['weekend_pct']}%",
                    f"{p['scatter_gini']:.3f}",
                    f"{p['bursts']['burst_score']:.1f}x",
                    str(p["risk_score"]),
                    indicators,
                ]
            )
        click.echo(
            format_table(
                [
                    "Author",
                    "Commits",
                    "LateNight%",
                    "Weekend%",
                    "Scatter(Gini)",
                    "BurstScore",
                    "RiskScore",
                    "Risk Indicators",
                ],
                tbl_rows,
            )
        )
        click.echo()

    # Detailed section for single-author or top risk profile
    focus = profiles[0] if profiles else None
    if focus and (author or focus["risk_score"] > 0):
        click.echo(f"PROFILE: {focus['author']}")
        click.echo()

        # Hour distribution bar
        click.echo("  Hour-of-day commit distribution (UTC):")
        hour_hist = focus["hour_distribution"]
        max_h = max(hour_hist) if hour_hist else 1
        for h in range(24):
            bar_len = int(hour_hist[h] * 20 / max_h) if max_h else 0
            bar = "#" * bar_len
            label = "**" if h in (0, 1, 2, 3, 4, 5, 22, 23) else "  "
            click.echo(f"    {h:02d}:00 {label} [{bar:<20}] {hour_hist[h]}")
        click.echo()

        # Sessions
        s = focus["sessions"]
        click.echo(
            f"  Sessions: {s['session_count']} sessions, "
            f"avg {s['avg_session_length_minutes']}min, "
            f"avg {s['avg_commits_per_session']} commits/session"
        )
        click.echo()

        # Top directories
        if focus["top_directories"]:
            click.echo("  Top directories:")
            for d in focus["top_directories"]:
                click.echo(f"    {d['directory']:30s} {d['file_count']} files")
            click.echo()
