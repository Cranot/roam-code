"""Orchestrates the full indexing pipeline."""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import logging
import os
import secrets
import sqlite3
import stat
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

from roam.atomic_io import atomic_write_text
from roam.db.connection import (
    INDEX_STATE_NAME,
    batched_in,
    find_project_root,
    get_db_path,
    get_index_lock_path,
    open_db,
)
from roam.index.discovery import discover_files

# Static reference to the Django post-resolver entry point. It is invoked
# dynamically by _run_post_resolvers via importlib/getattr; the explicit
# import gives the dead-export detector a real production edge.
from roam.index.django_post import resolve_all_django  # noqa: F401
from roam.index.file_roles import classify_file
from roam.index.incremental import get_index_changed_files
from roam.index.manifest import MATH_SIGNALS_VERSION, GitSnapshot, capture_git_snapshot, record_indexer_run
from roam.index.parser import (
    FOXPRO_MEMO_SUFFIXES,
    active_parse_issues,
    detect_language,
    extract_vue_template,
    get_parse_error_summary,
    memo_lookup_scope,
    parse_file,
    read_source,
    record_parse_issue,
    scan_template_references,
)
from roam.index.relations import build_file_edges, resolve_references
from roam.index.symbols import extract_references, extract_symbols
from roam.languages.generic_lang import GenericExtractor
from roam.observability import log_swallowed


@dataclass(frozen=True)
class _SourceSnapshot:
    data: bytes
    stat: os.stat_result

    @classmethod
    def read(cls, path: Path) -> _SourceSnapshot:
        before = path.stat()
        with path.open("rb") as source:
            return cls(source.read(), before)

    def stable_mtime(self, path: Path) -> float | None:
        """Return the captured mtime if the path still matches the read."""
        try:
            after = path.stat()
        except OSError:
            return None
        before = self.stat
        if (
            after.st_mtime_ns == before.st_mtime_ns
            and after.st_ctime_ns == before.st_ctime_ns
            and after.st_size == before.st_size == len(self.data)
            and after.st_ino == before.st_ino
            and after.st_dev == before.st_dev
        ):
            return before.st_mtime
        return None


def _format_count(n: int) -> str:
    """Format an integer with thousands separators."""
    return f"{n:,}"


def _compute_complexity(source: bytes) -> float:
    """Compute a simple indentation-based complexity metric.

    Returns average_depth * max_depth for non-blank lines.
    """
    lines = source.split(b"\n")
    depths = []
    for line in lines:
        expanded = line.expandtabs(4)
        stripped = expanded.lstrip()
        if not stripped:
            continue
        indent = len(expanded) - len(stripped)
        depths.append(indent / 4.0)  # Normalise to "levels"

    if not depths:
        return 0.0
    avg = sum(depths) / len(depths)
    mx = max(depths)
    return round(avg * mx, 2)


def _count_lines(source: bytes) -> int:
    return source.count(b"\n") + (1 if source and not source.endswith(b"\n") else 0)


def _try_import_get_extractor():
    """Try to import the language extractor registry."""
    try:
        from roam.languages.registry import get_extractor

        return get_extractor
    except ImportError:
        return None


def _try_import_graph():
    """Try to import graph computation modules."""
    try:
        from roam.graph.builder import build_symbol_graph
        from roam.graph.clusters import detect_clusters, label_clusters, store_clusters
        from roam.graph.pagerank import store_metrics

        return build_symbol_graph, store_metrics, detect_clusters, label_clusters, store_clusters
    except ImportError:
        return None, None, None, None, None


def _try_import_complexity():
    """Try to import symbol complexity module."""
    try:
        from roam.index.complexity import compute_and_store

        return compute_and_store
    except ImportError:
        return None


def _try_import_git_stats():
    """Try to import git stats module."""
    try:
        from roam.index.git_stats import collect_git_stats

        return collect_git_stats
    except ImportError:
        return None


def _try_import_effects():
    """Try to import the effect classification module."""
    try:
        from roam.analysis.effects import compute_and_store_effects

        return compute_and_store_effects
    except ImportError:
        return None


def _try_import_taint():
    """Try to import the taint analysis module."""
    try:
        from roam.analysis.taint import compute_and_store_taint

        return compute_and_store_taint
    except ImportError:
        return None


_quiet_mode = False


def _log(msg: str):
    if not _quiet_mode:
        sys.stderr.write(f"{msg}\n")
        sys.stderr.flush()


def _pid_is_running(pid: int) -> bool:
    """Return True when *pid* appears to refer to a live process.

    Windows must not use ``os.kill(pid, 0)``: signal zero maps to a console
    control event there and can interrupt the caller's process group. Native
    process-handle inspection is side-effect free. Inaccessible Windows
    processes are treated as live so recovery fails closed.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_is_running(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, SystemError):
        return False
    return True


def _windows_pid_is_running(pid: int) -> bool:
    """Side-effect-free Windows liveness probe using a process handle."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: no such PID
                return False
            return True
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return int(exit_code.value) == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, OSError, ValueError):
        return True


_INDEX_LIFECYCLE_VERSION = 1
_MAX_INDEX_CONTROL_BYTES = 4096


@dataclass(frozen=True)
class _IndexOwner:
    """Generation-bound identity of one index writer."""

    pid: int
    process_start: str | None
    generation: str


@dataclass
class _IndexLockClaim:
    """A held kernel lock plus the ownership generation published within it."""

    path: Path
    descriptor: int
    identity: tuple[int, int]
    owner: _IndexOwner
    recovery_required: bool
    recovery_reason: str | None
    locked: bool = True


def _process_start_identity(pid: int) -> str | None:
    """Return a PID-reuse-resistant process-start identity where available."""
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetProcessTimes.argtypes = (
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
            )
            kernel32.GetProcessTimes.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                creation = wintypes.FILETIME()
                exit_time = wintypes.FILETIME()
                kernel = wintypes.FILETIME()
                user = wintypes.FILETIME()
                if not kernel32.GetProcessTimes(handle, creation, exit_time, kernel, user):
                    return None
                ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
                return f"windows-filetime:{ticks}"
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, ValueError):
            return None

    proc_stat = Path(f"/proc/{pid}/stat")
    try:
        raw = proc_stat.read_text(encoding="ascii")
        # The command name in field 2 may contain spaces and parentheses.
        fields_after_name = raw[raw.rfind(")") + 2 :].split()
        start_ticks = fields_after_name[19]  # field 22 overall
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        if not boot_id or not start_ticks.isdigit():
            return None
        return f"linux-proc:{boot_id}:{start_ticks}"
    except (IndexError, OSError, UnicodeError):
        return None


def _owner_liveness(owner: _IndexOwner) -> bool | None:
    """Return True/False for a proven generation, or None when unprovable."""
    if not _pid_is_running(owner.pid):
        return False
    observed_start = _process_start_identity(owner.pid)
    if owner.process_start is None or observed_start is None:
        return None
    return secrets.compare_digest(owner.process_start, observed_start)


def _owner_payload(owner: _IndexOwner) -> dict[str, object]:
    return {
        "generation": owner.generation,
        "pid": owner.pid,
        "process_start": owner.process_start,
    }


def _serialize_lock_owner(owner: _IndexOwner) -> str:
    payload = {
        "kind": "roam-index-lock",
        "owner": _owner_payload(owner),
        "version": _INDEX_LIFECYCLE_VERSION,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"


def _serialize_index_state(state: str, owner: _IndexOwner) -> str:
    payload: dict[str, object] = {
        "generation": owner.generation,
        "state": state,
        "version": _INDEX_LIFECYCLE_VERSION,
    }
    if state == "in_progress":
        payload["owner"] = _owner_payload(owner)
    return json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"


def _parse_owner(value: object) -> _IndexOwner | None:
    if not isinstance(value, dict):
        return None
    pid = value.get("pid")
    process_start = value.get("process_start")
    generation = value.get("generation")
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or (process_start is not None and not isinstance(process_start, str))
        or not isinstance(generation, str)
        or len(generation) != 64
    ):
        return None
    try:
        bytes.fromhex(generation)
    except ValueError:
        return None
    return _IndexOwner(pid=pid, process_start=process_start, generation=generation)


def _decode_index_state(raw: str | None) -> tuple[str, _IndexOwner | int | None]:
    """Decode current and legacy state markers without guessing."""
    if raw is None:
        return "missing", None
    value = raw.strip()
    if value == "complete":
        return "complete", None
    if value.startswith("in_progress:"):
        try:
            return "legacy_in_progress", int(value.partition(":")[2])
        except ValueError:
            return "unknown", None
    try:
        payload = json.loads(value)
    except (json.JSONDecodeError, UnicodeError):
        return "unknown", None
    if not isinstance(payload, dict) or payload.get("version") != _INDEX_LIFECYCLE_VERSION:
        return "unknown", None
    state = payload.get("state")
    generation = payload.get("generation")
    if state == "complete" and isinstance(generation, str) and len(generation) == 64:
        try:
            bytes.fromhex(generation)
        except ValueError:
            return "unknown", None
        return "complete", None
    if state == "in_progress":
        owner = _parse_owner(payload.get("owner"))
        if owner is not None and owner.generation == generation:
            return "in_progress", owner
    return "unknown", None


def _decode_index_lock(raw: str | None) -> tuple[str, _IndexOwner | int | None]:
    """Decode current and legacy lock records."""
    if raw is None:
        return "missing", None
    value = raw.strip()
    if value == "released":
        return "released", None
    try:
        return "legacy", int(value)
    except ValueError:
        pass
    try:
        payload = json.loads(value)
    except (json.JSONDecodeError, UnicodeError):
        return "unknown", None
    if (
        isinstance(payload, dict)
        and payload.get("version") == _INDEX_LIFECYCLE_VERSION
        and payload.get("kind") == "roam-index-lock"
    ):
        owner = _parse_owner(payload.get("owner"))
        if owner is not None:
            return "owned", owner
    return "unknown", None


def _read_control_text(path: Path) -> str | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return handle.read(_MAX_INDEX_CONTROL_BYTES + 1)
    except FileNotFoundError:
        return None


def _lock_descriptor(descriptor: int) -> bool:
    """Acquire one non-blocking cross-platform kernel byte-range lock."""
    if os.name != "nt":
        import fcntl

        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LockFileEx.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    )
    kernel32.LockFileEx.restype = wintypes.BOOL
    overlapped = _Overlapped()
    ok = kernel32.LockFileEx(
        wintypes.HANDLE(msvcrt.get_osfhandle(descriptor)),
        0x00000002 | 0x00000001,  # EXCLUSIVE_LOCK | FAIL_IMMEDIATELY
        0,
        1,
        0,
        ctypes.byref(overlapped),
    )
    if ok:
        return True
    error = ctypes.get_last_error()
    if error in {32, 33}:  # sharing/lock violation
        return False
    raise ctypes.WinError(error)


def _unlock_descriptor(descriptor: int) -> None:
    if os.name != "nt":
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return

    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.UnlockFileEx.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    )
    kernel32.UnlockFileEx.restype = wintypes.BOOL
    overlapped = _Overlapped()
    if not kernel32.UnlockFileEx(
        wintypes.HANDLE(msvcrt.get_osfhandle(descriptor)),
        0,
        1,
        0,
        ctypes.byref(overlapped),
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def _descriptor_path_identity(descriptor: int, path: Path) -> tuple[int, int] | None:
    opened = os.fstat(descriptor)
    if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
        return None
    current = os.stat(path, follow_symlinks=False)
    identity = int(opened.st_dev), int(opened.st_ino)
    if identity != (int(current.st_dev), int(current.st_ino)):
        return None
    return identity


def _write_locked_owner(descriptor: int, owner: _IndexOwner) -> None:
    payload = _serialize_lock_owner(owner).encode("utf-8")
    os.lseek(descriptor, 0, os.SEEK_SET)
    written = 0
    while written < len(payload):
        count = os.write(descriptor, payload[written:])
        if count <= 0:
            raise OSError("short write while publishing index lock ownership")
        written += count
    os.ftruncate(descriptor, len(payload))
    os.fsync(descriptor)


def _claim_still_owned(claim: _IndexLockClaim) -> bool:
    try:
        if _descriptor_path_identity(claim.descriptor, claim.path) != claim.identity:
            return False
        os.lseek(claim.descriptor, 0, os.SEEK_SET)
        raw = os.read(claim.descriptor, _MAX_INDEX_CONTROL_BYTES + 1).decode("utf-8")
    except (OSError, UnicodeError):
        return False
    kind, owner = _decode_index_lock(raw)
    return kind == "owned" and owner == claim.owner


def _read_locked_control(descriptor: int) -> str:
    os.lseek(descriptor, 0, os.SEEK_SET)
    return os.read(descriptor, _MAX_INDEX_CONTROL_BYTES + 1).decode("utf-8")


def _recovery_requirement(state_path: Path, prior_lock_raw: str) -> tuple[bool, str | None] | None:
    """Classify a held claim as normal, recovery-required, or blocked.

    ``None`` means ownership cannot be proven safe and the claim must fail
    closed. A true first tuple element is carried into :meth:`Indexer.run` so
    direct callers cannot accidentally complete an interrupted DB using an
    incremental or light refresh.
    """
    try:
        raw = _read_control_text(state_path)
    except (OSError, UnicodeError):
        return None
    state, owner = _decode_index_state(raw)
    if state == "complete":
        return False, None
    if state == "legacy_in_progress" and isinstance(owner, int):
        if owner <= 0 or _pid_is_running(owner):
            return None
        return True, "legacy_interrupted_state"
    if state == "in_progress" and isinstance(owner, _IndexOwner):
        if _owner_liveness(owner) is not False:
            return None
        return True, "interrupted_generation"
    if state != "missing":
        return None

    # Pre-marker compatibility. The descriptor is already kernel-locked, so
    # this exact prior content cannot be changed by a cooperating writer while
    # it is classified and replaced. Empty content is a freshly created lock;
    # ``released`` is the legacy successful-cleanup marker.
    if not prior_lock_raw.strip():
        return False, None
    lock_kind, lock_owner = _decode_index_lock(prior_lock_raw)
    if lock_kind == "released":
        return False, None
    if lock_kind == "legacy" and isinstance(lock_owner, int):
        if lock_owner <= 0 or _pid_is_running(lock_owner):
            return None
        return True, "legacy_stale_lock"
    if lock_kind == "owned" and isinstance(lock_owner, _IndexOwner):
        if _owner_liveness(lock_owner) is not False:
            return None
        return True, "orphaned_lock_generation"
    return None


def _claim_index_lock(lock_path: Path) -> _IndexLockClaim | None:
    """Atomically claim the index through a held kernel lock.

    The lock pathname is never deleted during recovery or release.  Stale
    ownership is replaced only while this process holds the exact file
    descriptor's OS lock, eliminating exists/write and unlink-successor races.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        _log(f"Could not open index lock: {exc}")
        return None
    locked = False
    claim: _IndexLockClaim | None = None
    try:
        locked = _lock_descriptor(descriptor)
        if not locked:
            _log("Another indexing process owns the workspace. Exiting.")
            return None
        identity = _descriptor_path_identity(descriptor, lock_path)
        if identity is None:
            _log("Could not prove the index lock pathname identity. Exiting.")
            return None
        try:
            prior_lock_raw = _read_locked_control(descriptor)
        except (OSError, UnicodeError):
            _log("Could not read the held index lock generation. Exiting.")
            return None
        recovery = _recovery_requirement(lock_path.with_name(INDEX_STATE_NAME), prior_lock_raw)
        if recovery is None:
            _log("An index lifecycle owner is live or cannot be proven stale. Exiting.")
            return None
        recovery_required, recovery_reason = recovery
        owner = _IndexOwner(
            pid=os.getpid(),
            process_start=_process_start_identity(os.getpid()),
            generation=secrets.token_hex(32),
        )
        _write_locked_owner(descriptor, owner)
        if _descriptor_path_identity(descriptor, lock_path) != identity:
            _log("The index lock pathname changed during claim. Exiting.")
            return None
        claim = _IndexLockClaim(
            lock_path,
            descriptor,
            identity,
            owner,
            recovery_required,
            recovery_reason,
        )
    except OSError as exc:
        _log(f"Could not claim index lock: {exc}")
        _log("  If this looks unexpected, run `roam doctor` to diagnose your install.")
    finally:
        if claim is None:
            if locked:
                with contextlib.suppress(OSError):
                    _unlock_descriptor(descriptor)
            with contextlib.suppress(OSError):
                os.close(descriptor)
    return claim


def _release_index_lock(claim: _IndexLockClaim) -> None:
    """Release only this claim's held descriptor; never mutate the pathname."""
    if not claim.locked:
        return
    try:
        if not _claim_still_owned(claim):
            _log("Index lock ownership changed before release; preserving the current pathname.")
        _unlock_descriptor(claim.descriptor)
    except OSError as exc:
        log_swallowed(f"index.indexer:release_lock:{claim.path}", exc)
    finally:
        claim.locked = False
        try:
            os.close(claim.descriptor)
        except OSError as exc:
            log_swallowed(f"index.indexer:close_lock:{claim.path}", exc)


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _establish_sqlite_durability(project_root: Path) -> None:
    """Checkpoint and fsync the completed index before publishing completion."""
    db_path = get_db_path(project_root)
    connection = sqlite3.connect(str(db_path), timeout=30)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint is not None and int(checkpoint[0]) != 0:
            raise sqlite3.OperationalError("index WAL checkpoint remained busy")
        connection.commit()
    finally:
        connection.close()

    sync_flags = (os.O_RDWR if os.name == "nt" else os.O_RDONLY) | getattr(os, "O_CLOEXEC", 0)
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-journal")):
        try:
            descriptor = os.open(candidate, sync_flags)
        except FileNotFoundError:
            continue
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    _fsync_directory(db_path.parent)


def _semantic_activation_advice(conn, project_root: Path) -> str | None:
    """Return an index-time hint when semantic retrieve weighting is inert."""
    try:
        from roam.config import get_retrieve_config
        from roam.retrieve.semantic import semantic_coverage

        zeta = float(get_retrieve_config(project_root).get("zeta", 0.0) or 0.0)
        coverage = semantic_coverage(conn)
    except Exception:  # noqa: BLE001 -- advisory hint only; any failure suppresses the hint
        return None
    if zeta <= 0 or coverage["ready"] or int(coverage["symbols"]) <= 0:
        return None
    return (
        f"Search by meaning is unavailable ({coverage['embeddings']} of "
        f"{coverage['symbols']} symbols have search data). Text search is available."
    )


def _fhs_gather_max_cc(conn) -> dict[int, int]:
    """Factor 1 — return ``{file_id: max_cognitive_complexity}`` joined
    across all symbols in that file. Missing files default to 0 via the
    consumer's ``.get(fid, 0)``."""
    rows = conn.execute(
        "SELECT s.file_id, MAX(sm.cognitive_complexity) as max_cc "
        "FROM symbol_metrics sm JOIN symbols s ON s.id = sm.symbol_id "
        "GROUP BY s.file_id"
    ).fetchall()
    return {r["file_id"]: r["max_cc"] or 0 for r in rows}


def _fhs_gather_cycle_files_scc(conn, G) -> set:
    """Factor 3 (graph path) — Tarjan SCC over the in-memory ``G`` digraph
    catches ALL cycle lengths in O(V+E). Returns the set of file_ids that
    contain any symbol participating in any SCC. On any failure emits the
    Pattern-2 lineage warning + returns empty (degraded factor reads zero)."""
    try:
        from roam.graph.cycles import find_cycles

        sccs = find_cycles(G, min_size=2)
        cycle_symbol_ids: set = set()
        for scc in sccs:
            cycle_symbol_ids.update(scc)
        if not cycle_symbol_ids:
            return set()
        from roam.db.connection import batched_in

        rows_cyc = batched_in(
            conn,
            "SELECT DISTINCT file_id FROM symbols WHERE id IN ({ph})",
            list(cycle_symbol_ids),
        )
        return {r[0] for r in rows_cyc}
    except Exception as exc:
        log.warning(
            "_compute_file_health_scores: SCC cycle detection failed (%s: %s); "
            "Factor 3 (cycle membership) will read as zero across all files",
            type(exc).__name__,
            exc,
        )
        return set()


def _fhs_gather_cycle_files_sql(conn) -> set:
    """Factor 3 (no-graph fallback) — SQL 2-cycle self-join. Only catches
    A→B→A patterns; longer cycles are silently missed. Backwards-compat
    path for callers that don't build the NetworkX digraph first."""
    try:
        cycle_rows = conn.execute(
            "SELECT DISTINCT s.file_id FROM symbols s "
            "JOIN edges e1 ON e1.source_id = s.id "
            "JOIN edges e2 ON e2.target_id = s.id "
            "WHERE e1.target_id IN (SELECT source_id FROM edges WHERE target_id = s.id)"
        ).fetchall()
        return {r["file_id"] for r in cycle_rows}
    except Exception as exc:
        log.warning(
            "_compute_file_health_scores: 2-cycle SQL fallback failed (%s: %s); "
            "Factor 3 (cycle membership) will read as zero across all files",
            type(exc).__name__,
            exc,
        )
        return set()


def _fhs_gather_god_files(conn) -> set:
    """Factor 4 — return file_ids containing any symbol with combined
    in/out degree > 20 (the god-component threshold). Pattern-2 lineage
    on degraded read."""
    try:
        god_rows = conn.execute(
            "SELECT DISTINCT s.file_id FROM symbols s "
            "JOIN graph_metrics gm ON gm.symbol_id = s.id "
            "WHERE (gm.in_degree + gm.out_degree) > 20"
        ).fetchall()
        return {r["file_id"] for r in god_rows}
    except Exception as exc:
        log.warning(
            "_compute_file_health_scores: god-component query failed (%s: %s); "
            "Factor 4 (god component) will read as zero across all files",
            type(exc).__name__,
            exc,
        )
        return set()


def _fhs_gather_dead_export_ratios(conn) -> dict[int, float]:
    """Factor 5 — return ``{file_id: dead_export_count / total_exports}``
    where dead = exported symbol with zero in-degree. Pattern-2 lineage
    on degraded read."""
    try:
        dead_rows = conn.execute(
            "SELECT s.file_id, "
            "COUNT(*) as total_exports, "
            "SUM(CASE WHEN gm.in_degree = 0 THEN 1 ELSE 0 END) as dead "
            "FROM symbols s "
            "LEFT JOIN graph_metrics gm ON gm.symbol_id = s.id "
            "WHERE s.is_exported = 1 "
            "GROUP BY s.file_id"
        ).fetchall()
        result: dict[int, float] = {}
        for r in dead_rows:
            total = r["total_exports"] or 1
            dead = r["dead"] or 0
            result[r["file_id"]] = dead / total
        return result
    except Exception as exc:
        log.warning(
            "_compute_file_health_scores: dead-export query failed (%s: %s); "
            "Factor 5 (dead export ratio) will read as zero across all files",
            type(exc).__name__,
            exc,
        )
        return {}


def _fhs_gather_file_stats(conn) -> dict[int, dict]:
    """Factors 2/6/7 — return ``{file_id: {churn, complexity, entropy}}``
    sourced from ``file_stats``. Missing files default per consumer."""
    stats: dict[int, dict] = {}
    stat_rows = conn.execute("SELECT file_id, total_churn, complexity, cochange_entropy FROM file_stats").fetchall()
    for r in stat_rows:
        stats[r["file_id"]] = {
            "churn": r["total_churn"] or 0,
            "complexity": r["complexity"] or 0,
            "entropy": r["cochange_entropy"],
        }
    return stats


def _fhs_compute_churn_percentiles(stats: dict[int, dict]) -> tuple[float, float]:
    """Factor 7 helper — derive p50/p90 churn from the positive-churn
    population. Returns ``(1, 1)`` on empty input so the consumer's
    comparison-against-threshold stays well-defined."""
    churns = sorted(s["churn"] for s in stats.values() if s["churn"] > 0)
    if not churns:
        return 1, 1
    n = len(churns)
    k50 = (n - 1) * 0.5
    churn_p50 = churns[int(k50)] + (k50 - int(k50)) * (churns[min(int(k50) + 1, n - 1)] - churns[int(k50)])
    k90 = (n - 1) * 0.9
    churn_p90 = churns[int(k90)] + (k90 - int(k90)) * (churns[min(int(k90) + 1, n - 1)] - churns[int(k90)])
    return churn_p50, churn_p90


def _fhs_score_one_file(
    fid: int,
    max_cc_by_file: dict[int, int],
    cycle_files: set,
    god_files: set,
    dead_by_file: dict[int, float],
    stats: dict[int, dict],
    churn_p50: float,
    churn_p90: float,
) -> float:
    """Apply the 7-factor health-score recipe to one file. Returns a
    rounded score in [1.0, 10.0]. Factors 1-6 each subtract from a
    perfect-10 floor; Factor 7 (churn amplification) only fires when the
    score already dropped below the band threshold so a high-churn-but-
    healthy file isn't penalised by churn alone."""
    score = 10.0
    # Factor 1: Max cognitive complexity (0 to -4 points)
    max_cc = max_cc_by_file.get(fid, 0)
    if max_cc >= 40:
        score -= 4.0
    elif max_cc >= 25:
        score -= 3.0
    elif max_cc >= 15:
        score -= 2.0
    elif max_cc >= 8:
        score -= 1.0
    # Factor 2: File-level complexity (0 to -1.5 points)
    file_cx = stats.get(fid, {}).get("complexity", 0) or 0
    if file_cx > 20:
        score -= 1.5
    elif file_cx > 10:
        score -= 1.0
    elif file_cx > 5:
        score -= 0.5
    # Factor 3: Cycle membership (-1.5 points)
    if fid in cycle_files:
        score -= 1.5
    # Factor 4: God component (-1.0 points)
    if fid in god_files:
        score -= 1.0
    # Factor 5: Dead export ratio (0 to -1.0 points)
    dead_ratio = dead_by_file.get(fid, 0)
    if dead_ratio > 0.5:
        score -= 1.0
    elif dead_ratio > 0.2:
        score -= 0.5
    # Factor 6: Co-change entropy (0 to -1.0 points)
    entropy = stats.get(fid, {}).get("entropy")
    if entropy is not None and entropy > 0.85:
        score -= 1.0
    elif entropy is not None and entropy > 0.7:
        score -= 0.5
    # Clamp to [1, 10] BEFORE Factor 7 — the churn amplifier reads the
    # pre-clamped band threshold (<6 / <5) to decide whether to fire.
    score = max(1.0, min(10.0, score))
    # Factor 7: Churn amplification — low health + high churn = worse.
    churn = stats.get(fid, {}).get("churn", 0)
    if churn > churn_p90 and score < 6:
        score = max(1.0, score - 1.0)
    elif churn > churn_p50 and score < 5:
        score = max(1.0, score - 0.5)
    return round(max(1.0, min(10.0, score)), 1)


def _fhs_persist_scores(conn, updates: list[tuple[float, int]]) -> None:
    """UPSERT computed scores into ``file_stats.health_score`` in one
    transaction. Idempotent — second call with the same inputs is a no-op
    at the row level (ON CONFLICT UPDATE writes the same value back)."""
    with conn:
        conn.executemany(
            "INSERT INTO file_stats (health_score, file_id) VALUES (?, ?) "
            "ON CONFLICT(file_id) DO UPDATE SET health_score = excluded.health_score",
            updates,
        )


def _compute_file_health_scores(conn, G=None):
    """Compute a 1-10 health score for every file, fusing all signals.

    Factors (CodeScene-inspired composite):
    1. Max cognitive complexity of any function in the file (brain method)
    2. File-level indentation complexity
    3. Cycle membership (any symbol in a cycle?)
    4. God component membership (any symbol with degree > 20?)
    5. Dead export ratio
    6. Co-change entropy (high = shotgun surgery)
    7. Churn-weighted amplification (high churn + low health = worse)

    Score: 10 = healthy, 1 = critical. Stored in file_stats.health_score.

    *G* is an optional pre-built NetworkX DiGraph.  When supplied, cycle
    membership is determined via Tarjan SCC (``nx.strongly_connected_components``),
    which correctly identifies ALL cycle lengths in O(V+E).  When *G* is
    ``None`` the function falls back to a SQL 2-cycle self-join heuristic
    (only catches A→B→A patterns) for backwards compatibility.

    Implementation: split across ``_fhs_*`` helpers; this orchestrator
    wires them together. Each gather helper carries Pattern-2 lineage
    (degraded factor reads zero with a warning) so a single SQL failure
    can't poison the whole score.
    """
    files = conn.execute("SELECT id, path FROM files").fetchall()
    if not files:
        return
    max_cc_by_file = _fhs_gather_max_cc(conn)
    cycle_files = _fhs_gather_cycle_files_scc(conn, G) if G is not None else _fhs_gather_cycle_files_sql(conn)
    god_files = _fhs_gather_god_files(conn)
    dead_by_file = _fhs_gather_dead_export_ratios(conn)
    stats = _fhs_gather_file_stats(conn)
    churn_p50, churn_p90 = _fhs_compute_churn_percentiles(stats)
    updates = [
        (
            _fhs_score_one_file(
                f["id"],
                max_cc_by_file,
                cycle_files,
                god_files,
                dead_by_file,
                stats,
                churn_p50,
                churn_p90,
            ),
            f["id"],
        )
        for f in files
    ]
    _fhs_persist_scores(conn, updates)
    _log(f"  Health scores for {len(updates)} files")


def _compute_cognitive_load(conn):
    """Compute a 0-100 cognitive load index per file.

    Combines five signals into a single 'how hard is this file to
    understand' metric.  Higher = harder to grok.

    Factors:
      1. Max cognitive complexity (brain method)  — 30%
      2. Avg nesting depth across symbols         — 15%
      3. Dependency surface (fan-in + fan-out)     — 20%
      4. Co-change entropy                         — 15%
      5. Dead export ratio                         — 10%
      6. File size (line count)                    — 10%
    """
    files = conn.execute("SELECT id, line_count FROM files").fetchall()
    if not files:
        return

    # 1. Max CC per file
    max_cc = {}
    for r in conn.execute(
        "SELECT s.file_id, MAX(sm.cognitive_complexity) as m "
        "FROM symbol_metrics sm JOIN symbols s ON s.id = sm.symbol_id "
        "GROUP BY s.file_id"
    ).fetchall():
        max_cc[r["file_id"]] = r["m"] or 0

    # 2. Avg nesting depth per file
    avg_nest = {}
    for r in conn.execute(
        "SELECT s.file_id, AVG(sm.nesting_depth) as a "
        "FROM symbol_metrics sm JOIN symbols s ON s.id = sm.symbol_id "
        "GROUP BY s.file_id"
    ).fetchall():
        avg_nest[r["file_id"]] = r["a"] or 0

    # 3. Dependency surface per file (sum of in_degree + out_degree for symbols)
    dep_surface = {}
    for r in conn.execute(
        "SELECT s.file_id, SUM(gm.in_degree + gm.out_degree) as total "
        "FROM graph_metrics gm JOIN symbols s ON s.id = gm.symbol_id "
        "GROUP BY s.file_id"
    ).fetchall():
        dep_surface[r["file_id"]] = r["total"] or 0

    # 4. Co-change entropy (already in file_stats)
    entropy = {}
    for r in conn.execute(
        "SELECT file_id, cochange_entropy FROM file_stats WHERE cochange_entropy IS NOT NULL"
    ).fetchall():
        entropy[r["file_id"]] = r["cochange_entropy"] or 0

    # 5. Dead export ratio per file
    dead_ratio = {}
    for r in conn.execute(
        "SELECT s.file_id, "
        "COUNT(*) as total, "
        "SUM(CASE WHEN gm.in_degree = 0 THEN 1 ELSE 0 END) as dead "
        "FROM symbols s "
        "LEFT JOIN graph_metrics gm ON gm.symbol_id = s.id "
        "WHERE s.is_exported = 1 "
        "GROUP BY s.file_id"
    ).fetchall():
        total = r["total"] or 1
        dead_ratio[r["file_id"]] = (r["dead"] or 0) / total

    updates = []
    for f in files:
        fid = f["id"]
        lc = f["line_count"] or 0

        cc_norm = min((max_cc.get(fid, 0)) / 50, 1.0)  # 50+ = max
        nest_norm = min((avg_nest.get(fid, 0)) / 6, 1.0)  # 6+ = max
        dep_norm = min((dep_surface.get(fid, 0)) / 40, 1.0)  # 40+ = max
        ent_norm = min(entropy.get(fid, 0), 1.0)  # already 0-1
        dead_norm = min(dead_ratio.get(fid, 0), 1.0)  # already 0-1
        size_norm = min(lc / 500, 1.0)  # 500+ = max

        score = (
            cc_norm * 0.30 + nest_norm * 0.15 + dep_norm * 0.20 + ent_norm * 0.15 + dead_norm * 0.10 + size_norm * 0.10
        )
        load = round(score * 100, 1)
        updates.append((load, fid))

    with conn:
        conn.executemany(
            "INSERT INTO file_stats (cognitive_load, file_id) VALUES (?, ?) "
            "ON CONFLICT(file_id) DO UPDATE SET cognitive_load = excluded.cognitive_load",
            updates,
        )

    _log(f"  Cognitive load for {len(updates)} files")


def _seed_parent_ids_for_batch_parent_linking(conn, file_id, symbols):
    """Load existing parent ids once so symbol storage preserves links without N+1 reads."""
    parent_names = sorted({sym.get("parent_name") for sym in symbols if sym.get("parent_name")})
    if not parent_names:
        return {}

    rows = batched_in(
        conn,
        "SELECT id, name FROM symbols WHERE file_id = ? AND name IN ({ph}) ORDER BY id",
        parent_names,
        pre=[file_id],
    )
    parent_ids_by_name = {}
    for row in rows:
        parent_ids_by_name.setdefault(row["name"], row["id"])
    return parent_ids_by_name


def _store_symbols(conn, file_id, rel_path, symbols, all_symbol_rows, extractor_version=None):
    """Insert extracted symbols into the DB and populate all_symbol_rows.

    *extractor_version* is the ``VERSION`` class attribute from the
    :class:`LanguageExtractor` subclass that produced *symbols*. Stamped
    onto every row so future ``roam doctor`` runs can detect that the
    extractor's shape has drifted since the index was built (Audit A6).
    None falls back to NULL — pre-A6 callers and tests that bypass the
    indexer pipeline get the same value they would have written before.
    """
    if not symbols:
        return

    seeded_parents = _seed_parent_ids_for_batch_parent_linking(conn, file_id, symbols)
    insert_sql = """INSERT INTO symbols
       (file_id, name, qualified_name, kind, signature,
        line_start, line_end, docstring, visibility,
        is_exported, parent_id, default_value,
        is_async, decorators, extractor_version)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

    insert_rows = []
    for sym in symbols:
        insert_rows.append(
            (
                file_id,
                sym["name"],
                sym["qualified_name"],
                sym["kind"],
                sym["signature"],
                sym["line_start"],
                sym["line_end"],
                sym["docstring"],
                sym["visibility"],
                1 if sym["is_exported"] else 0,
                seeded_parents.get(sym.get("parent_name")),
                sym.get("default_value"),
                1 if sym.get("is_async") else 0,
                sym.get("decorators") or "",
                extractor_version,
            )
        )

    # Avoid the N+1 execute-per-symbol pattern by inserting the whole batch
    # at once, then resolving IDs and parent links with batched queries.
    max_id_before = conn.execute("SELECT COALESCE(MAX(id), 0) FROM symbols").fetchone()[0]
    conn.executemany(insert_sql, insert_rows)

    new_rows = conn.execute(
        "SELECT id, name, qualified_name, kind, line_start, line_end "
        "FROM symbols WHERE file_id = ? AND id > ? ORDER BY id",
        (file_id, max_id_before),
    ).fetchall()

    def _row_key(row):
        return (row["name"], row["qualified_name"], row["kind"], row["line_start"], row["line_end"])

    def _sym_key(sym):
        return (sym["name"], sym["qualified_name"], sym["kind"], sym["line_start"], sym["line_end"])

    if len(new_rows) == len(symbols):
        symbol_ids = [row["id"] for row in new_rows]
    else:
        # Defensive: if autoincrement ordering ever diverges from insertion
        # order, match rows back to symbols by their identifying fields.
        row_by_key = {_row_key(row): row["id"] for row in new_rows}
        symbol_ids = [row_by_key.get(_sym_key(sym)) for sym in symbols]

    from roam.index.parser import detect_language
    from roam.languages.registry import JS_FAMILY_LANGUAGES

    js_owners = detect_language(rel_path) in JS_FAMILY_LANGUAGES
    is_python = rel_path.endswith((".py", ".pyi"))
    # Keep the INSERT values separate from owners resolved inside this batch.
    parent_ids_by_name = seeded_parents.copy()
    if not (js_owners or is_python):
        for sym, sym_id in zip(symbols, symbol_ids):
            parent_ids_by_name.setdefault(sym["name"], sym_id)

    # JS/TS extractors normally emit owners before their children. Keep
    # that association for same-named type and value declarations.
    hoisted_functions = {}
    if js_owners:
        for sym, sym_id in zip(symbols, symbol_ids):
            if sym["kind"] == "function" and (sym.get("signature") or "").startswith(("function ", "function* ")):
                name = sym["qualified_name"]
                hoisted_functions[name] = None if name in hoisted_functions else sym_id

    preceding_owners = {}
    preceding_value_owners = {}
    parent_updates = []
    stored_parents = {}
    python_scope_ids = {}
    for sym, sym_id in zip(symbols, symbol_ids):
        parent_name = sym.get("parent_name")
        parent_id = (
            (preceding_owners if js_owners or is_python else parent_ids_by_name).get(parent_name)
            if parent_name
            else None
        )
        if (
            parent_name in hoisted_functions
            and sym["kind"] == "function"
            and (sym.get("signature") or "").endswith(";")
        ):
            # Direct function assignments use value bindings. An interface or
            # type alias cannot displace a preceding value or a hoisted function.
            parent_id = preceding_value_owners.get(parent_name)
        if js_owners and parent_id is None and parent_name and sym["qualified_name"].startswith(parent_name + "."):
            parent_id = hoisted_functions.get(parent_name)
        if is_python and sym["kind"] == "function" and parent_name:
            parent_id = python_scope_ids.get(parent_name)
        if is_python and sym["kind"] in ("function", "method", "property", "validator"):
            python_scope_ids[sym["qualified_name"]] = sym_id
        stored_parents[sym_id] = parent_id
        if parent_id != seeded_parents.get(parent_name):
            parent_updates.append((parent_id, sym_id))
        name = sym["qualified_name"]
        preceding_owners[name] = sym_id
        if name in hoisted_functions and sym["kind"] not in {"interface", "type_alias"}:
            preceding_value_owners[name] = sym_id

    if parent_updates:
        conn.executemany("UPDATE symbols SET parent_id = ? WHERE id = ?", parent_updates)

    for sym, sym_id in zip(symbols, symbol_ids):
        all_symbol_rows[sym_id] = {
            "parent_id": stored_parents[sym_id],
            "id": sym_id,
            "file_id": file_id,
            "file_path": rel_path,
            "name": sym["name"],
            "qualified_name": sym["qualified_name"],
            "kind": sym["kind"],
            "signature": sym.get("signature"),
            "is_exported": bool(sym.get("is_exported")),
            "is_python_local": is_python and sym["kind"] == "function" and bool(sym.get("parent_name")),
            "line_start": sym["line_start"],
            # W708: include line_end so the relations resolver's
            # _closest_symbol fallback can identify the containing
            # method/function for a reference. Without this every
            # ref inside a method whose qualified scope (e.g.
            # ``Indexer._do_run``) doesn't appear as a top-level key
            # in symbols_by_name silently re-attributes to syms[0]
            # (the first symbol in the file by line_start).
            "line_end": sym["line_end"],
            "decorators": sym.get("decorators"),
        }


def _relink_annotations(conn):
    """Re-link annotations to current symbol IDs via qualified_name.

    After reindex, symbol IDs change.  This function updates the
    ``symbol_id`` column of annotations that have a ``qualified_name``
    recorded, matching them against the new symbols table.
    """
    try:
        conn.execute(
            "UPDATE annotations SET symbol_id = ("
            "  SELECT s.id FROM symbols s "
            "  WHERE s.qualified_name = annotations.qualified_name "
            "  LIMIT 1"
            ") WHERE qualified_name IS NOT NULL"
        )
    except Exception as exc:
        # Loud-fallback per CLAUDE.md §"Make fallback chains loud" — a missing
        # annotations table is expected (fresh DB), but a sqlite error here
        # silently leaves annotations unlinked to the new symbol IDs. Surface
        # the lineage so a genuine relink failure is not mistaken for "no
        # annotations to relink".
        log_swallowed("index.indexer:relink_annotations", exc)


def _backup_annotations(db_path):
    """Read all annotations from the DB before force-reindex deletes it."""
    import gc
    import sqlite3

    if not db_path.exists():
        return []
    conn = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        # Check if annotations table exists
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='annotations'").fetchone()
        if not tables:
            return []
        rows = conn.execute("SELECT * FROM annotations").fetchall()
        result = [dict(r) for r in rows]
    except Exception as exc:
        # Pattern-2 lineage: this is a data-loss path. force-reindex is
        # about to unlink the DB (see _reset_index_for_force, ~line 1158);
        # if we silently return [] here, user annotations vanish with no
        # signal. Emit a WARN so an operator can see WHY annotations went
        # missing after a force rebuild.
        log.warning(
            "_backup_annotations: failed to read annotations from %s "
            "(%s: %s); force-reindex may proceed and existing annotations "
            "will not be restored",
            db_path,
            type(exc).__name__,
            exc,
        )
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — see cleanup rationale below
                # Intentional silent guard: best-effort close in a finally
                # block — the real error (if any) was already surfaced by
                # the try-body's WARN above; a close failure must not mask it.
                pass
        del conn
        gc.collect()  # Release file handles on Windows

    # Also write to JSON backup for crash safety
    backup_path = db_path.parent / "annotations_backup.json"
    try:
        import json

        backup_path.write_text(
            json.dumps(result, default=str),
            encoding="utf-8",
        )
    except Exception as exc:
        # Pattern-2 lineage: secondary crash-safety backup failed. The
        # primary in-memory copy is still returned for restore, but the
        # on-disk JSON safety net is now empty — warn so an operator who
        # later relies on the JSON backup learns why it's missing.
        log.warning(
            "_backup_annotations: failed to write JSON crash-safety backup "
            "to %s (%s: %s); in-memory restore path is still active",
            backup_path,
            type(exc).__name__,
            exc,
        )

    return result


def _annotation_restore_rows_without_stale_ids(saved):
    """Return insert rows that exclude IDs invalidated by force-reindex."""
    return [
        (
            ann.get("qualified_name"),
            ann.get("file_path"),
            ann.get("tag"),
            ann["content"],
            ann.get("author"),
            ann.get("created_at"),
            ann.get("expires_at"),
        )
        for ann in saved
    ]


def _restore_annotations(conn, saved):
    """Re-insert saved annotations and re-link to new symbol IDs."""
    if not saved:
        return
    conn.executemany(
        "INSERT INTO annotations "
        "(qualified_name, file_path, tag, content, author, "
        " created_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        _annotation_restore_rows_without_stale_ids(saved),
    )
    _relink_annotations(conn)
    _log(f"  Restored {len(saved)} annotations")


def _file_ids_for_paths(conn, paths: list[str]) -> list[int]:
    """Return existing file IDs for repo-relative paths."""
    if not paths:
        return []
    rows = batched_in(conn, "SELECT id FROM files WHERE path IN ({ph})", paths)
    return [row["id"] for row in rows]


def _clear_nullable_symbol_refs(conn, file_ids: list[int]) -> None:
    """Clear optional references before deleting files' symbols."""
    if not file_ids:
        return
    sym_rows = batched_in(conn, "SELECT id FROM symbols WHERE file_id IN ({ph})", file_ids)
    sym_ids = [r[0] for r in sym_rows]
    if not sym_ids:
        return
    ph = ",".join("?" for _ in sym_ids)
    for cleanup_sql in [
        f"UPDATE runtime_stats SET symbol_id = NULL WHERE symbol_id IN ({ph})",
        f"UPDATE vulnerabilities SET matched_symbol_id = NULL WHERE matched_symbol_id IN ({ph})",
    ]:
        try:
            conn.execute(cleanup_sql, sym_ids)
        except Exception as exc:
            # Loud-fallback per CLAUDE.md §"Make fallback chains loud" — a
            # missing runtime_stats / vulnerabilities table is expected on
            # older DBs, but a genuine sqlite error silently leaves dangling
            # symbol_id references after the file's symbols are deleted.
            # Surface the lineage to distinguish expected-absence from a
            # broken cascade.
            log_swallowed("index.indexer:clear_nullable_symbol_refs", exc)


def _delete_changed_files(conn, paths: list[str]) -> None:
    """Delete changed file rows after clearing nullable symbol references."""
    if not paths:
        return
    rows = batched_in(conn, "SELECT id FROM files WHERE path IN ({ph})", paths)
    file_ids = [row["id"] for row in rows]
    _clear_nullable_symbol_refs(conn, file_ids)
    if file_ids:
        batched_in(conn, "DELETE FROM files WHERE id IN ({ph})", file_ids)


def _merge_existing_symbols(conn, all_symbol_rows: dict) -> None:
    # W708: also select line_end so the relations resolver's
    # _closest_symbol fallback can identify the containing
    # method/function for a reference on incremental reindex
    # paths (where most symbols come from this merge, not from
    # _store_symbols).
    existing_rows = conn.execute(
        "SELECT s.id, s.file_id, s.name, s.qualified_name, s.kind, "
        "s.is_exported, s.signature, s.parent_id, s.line_start, s.line_end, s.decorators, f.path as file_path "
        "FROM symbols s JOIN files f ON s.file_id = f.id"
    ).fetchall()
    for row in existing_rows:
        sid = row["id"]
        if sid in all_symbol_rows:
            continue
        all_symbol_rows[sid] = {
            "id": sid,
            "file_id": row["file_id"],
            "file_path": row["file_path"],
            "name": row["name"],
            "qualified_name": row["qualified_name"],
            "kind": row["kind"],
            "signature": row["signature"],
            "parent_id": row["parent_id"],
            "is_exported": bool(row["is_exported"]),
            "is_python_local": (
                row["file_path"].endswith((".py", ".pyi"))
                and row["kind"] == "function"
                and row["parent_id"] is not None
            ),
            "line_start": row["line_start"],
            "line_end": row["line_end"],
            "decorators": row["decorators"],
        }


def _refresh_file_id_map(conn, file_id_by_path: dict) -> None:
    """Refresh ``{path: file_id}`` after file rows have changed."""
    for row in conn.execute("SELECT id, path FROM files").fetchall():
        file_id_by_path[row["path"]] = row["id"]


# --- Framework post-resolver plumbing -------------------------------------
# The four post-resolution passes (django / pytest fixtures / laravel /
# registry-dispatch) share identical try/except scaffolding around a single
# framework resolver. The spec table below is the data ("which resolvers
# exist, how to label their output"); _run_one_post_resolver is the mechanism
# ("run one resolver safely, log + record the step"). Kept at module scope so
# the Indexer class body holds orchestration, not resolver trivia.


class _PostResolverSpec:
    """One framework post-resolution pass.

    Attributes:
        module: dotted module path to import lazily inside the try block.
        attr: resolver callable name on that module.
        extra_args: positional args to pass after ``conn`` (e.g. ``self.root``).
        extra_kwargs: keyword args to pass to the resolver (e.g.
            ``{"quiet": True}`` for the django resolver, which otherwise
            emits its own log lines duplicating the Indexer's summary).
        step: stable step id for ``_record_step`` / ``roam doctor``.
        skip_label: text used in the "<label> skipped" log line on failure.
        format: callable(result) -> str | None; the success log line (after
            the shared "  " indent), or None to stay silent on a no-op result.
    """

    __slots__ = (
        "module",
        "attr",
        "extra_args",
        "extra_kwargs",
        "step",
        "skip_label",
        "format",
    )

    def __init__(self, module, attr, extra_args, extra_kwargs, step, skip_label, format):
        self.module = module
        self.attr = attr
        self.extra_args = extra_args
        self.extra_kwargs = extra_kwargs
        self.step = step
        self.skip_label = skip_label
        self.format = format


def _fmt_django_resolver(counts: dict) -> str | None:
    """Format django resolver counts; None when nothing was updated."""
    if not counts or not any(counts.values()):
        return None
    parts = []
    if counts.get("models_updated"):
        parts.append(f"{counts['models_updated']} model(s)")
    if counts.get("fields_updated"):
        parts.append(f"{counts['fields_updated']} field(s)")
    if counts.get("relationships_created"):
        parts.append(f"{counts['relationships_created']} relationship edge(s)")
    return f"Django: {', '.join(parts)}" if parts else None


def _make_edge_count_formatter(label: str, noun: str):
    """Build a success-line formatter for an integer edge-count resolver."""

    def fmt(count):
        return f"{label}: {count} {noun}" if count else None

    return fmt


class _Phase5SourceCache:
    """Bounded in-memory cache of ``(raw_source_bytes, tree)`` for Phase 5.

    Extracted from ``Indexer`` to localize the Phase 2 -> Phase 5 source/tree
    handoff. Phase 2 parsing stashes each file's parsed ``(source, tree)`` here
    via ``capture``; Phase 5 (effects + taint) pulls the whole dict out via
    ``for_handoff`` so it doesn't re-open + re-parse every file on disk.

    Attributes:
        _cache: ``{rel_path: (source_bytes, tree)}`` or ``None`` before the
            first successful capture / after ``clear``. ``None`` => Phase 5
            takes the original disk-read path.
        _bytes: running total of cached source bytes.
        _skipped: count of files rejected for exceeding the cap (diagnostic;
            not currently surfaced).
    """

    __slots__ = ("_cache", "_bytes", "_skipped")

    def __init__(self):
        self._cache = None
        self._bytes = 0
        self._skipped = 0

    @staticmethod
    def _cap_bytes() -> int:
        """Return the max-bytes ceiling for the cache.

        Default 512 MiB. Override via ``ROAM_PHASE5_CACHE_MAX_BYTES``. A
        value <= 0 disables the cache entirely (forces Phase 5 to read+parse
        from disk, matching pre-W440 behaviour — useful for memory-constrained
        environments).
        """
        try:
            raw = os.environ.get("ROAM_PHASE5_CACHE_MAX_BYTES", "").strip()
            if not raw:
                return 512 * 1024 * 1024
            return int(raw)
        except (TypeError, ValueError):
            return 512 * 1024 * 1024

    def capture(self, rel_path: str, source: bytes, tree) -> None:
        """Stash ``(source, tree)`` for Phase 5 to reuse.

        Bounded by ``_cap_bytes``: once the running total approaches the cap
        the cache stops growing and the remaining files fall back to disk I/O
        in Phase 5. Cap is bytes only — tree-sitter Tree objects are opaque C
        pointers and not counted; on roam-code ~470 files the bytes cost
        (~5MB) dominates the tree pointer cost (negligible).
        """
        if source is None or tree is None:
            return
        cap = self._cap_bytes()
        if cap <= 0:
            return
        if self._cache is None:
            self._cache = {}
        if self._bytes + len(source) > cap:
            self._skipped += 1
            return
        self._cache[rel_path] = (source, tree)
        self._bytes += len(source)

    def for_handoff(self) -> dict | None:
        """Return the cache for Phase 5 (``clear`` releases it after use)."""
        return self._cache

    def clear(self) -> None:
        """Release the cache after effects + taint complete."""
        self._cache = None
        self._bytes = 0


class _PhaseTimer:
    """Human-facing phase progress + wall-clock timing bookkeeping.

    Owns the ``[n/N] label...`` log lines and the ``phase_timings`` map that
    is persisted into the index manifest. Kept outside ``Indexer`` so the
    orchestrator class focuses on pipeline logic, not UI/timing state.
    """

    _PHASE_COUNT = 7
    _PHASE_KEYS = (
        "discover",  # git ls-files + change detection (implicit phase 0)
        "parse_extract",  # phase 1: Parsing & extracting symbols
        "resolve",  # phase 2: Resolving references
        "graph_metrics",  # phase 3: Computing graph metrics
        "git_analysis",  # phase 4: Analyzing git history
        "effects_taint",  # phase 5: Computing effects & taint flow
        "health_load",  # phase 6: Computing health & cognitive load
        "search_indexes",  # phase 7: Building search indexes
    )

    def __init__(self, quiet: bool, log: Callable[[str], None]):
        self._quiet = quiet
        self._log = log
        self._phase_timings: dict[str, float] = {}
        self._phase_open: tuple[str, float] | None = None

    @property
    def timings(self) -> dict[str, float]:
        """Return the accumulated phase timings map."""
        return self._phase_timings

    def record_phase(self, key: str, seconds: float) -> None:
        """Persist one phase wall-clock into ``_phase_timings``."""
        prev = float(self._phase_timings.get(key, 0.0))
        self._phase_timings[key] = round(prev + max(0.0, float(seconds)), 3)

    def begin_phase(self, n: int, label: str) -> None:
        """Emit a ``[n/N] label...`` line and open the phase timer."""
        self.close_open_phase()
        if 1 <= n < len(self._PHASE_KEYS):
            key = self._PHASE_KEYS[n]
        else:
            key = f"phase_{n}"
        self._phase_open = (key, time.perf_counter())
        if not self._quiet:
            self._log(f"  [{n}/{self._PHASE_COUNT}] {label}")

    def close_open_phase(self) -> None:
        """Close the currently open phase, if any."""
        if self._phase_open is None:
            return
        key, t_start = self._phase_open
        self.record_phase(key, time.perf_counter() - t_start)
        self._phase_open = None


class _ProcessingProgress:
    """Own the per-file processing progress UI and periodic commits."""

    __slots__ = ("_bar_ctx", "_bar_obj", "_enabled", "_log", "_quiet")

    def __init__(self, enabled: bool, quiet: bool, log: Callable[[str], None]):
        self._enabled = enabled
        self._quiet = quiet
        self._log = log
        self._bar_ctx = None
        self._bar_obj = None

    def begin_processing(self, total: int) -> None:
        """Open the click progress bar when enabled and useful."""
        if not self._enabled or self._quiet or total <= 0:
            return
        try:
            import click

            self._bar_ctx = click.progressbar(
                length=total,
                label="Processing",
                file=sys.stderr,
                width=36,
            )
            self._bar_obj = self._bar_ctx.__enter__()
        except Exception:  # noqa: BLE001 -- progress bar is cosmetic; fall back to no bar on any failure
            self._bar_ctx = None
            self._bar_obj = None

    def advance_processing(self, conn, index: int, total: int) -> None:
        """Advance progress display and keep the incremental commit cadence."""
        if self._bar_obj is not None:
            self._bar_obj.update(1)
        elif (index % 100 == 0) or (index == total):
            self._log(f"  Processing {index}/{total} files...")

        if (index % 100 == 0) or (index == total):
            conn.commit()

    def finish_processing(self) -> None:
        """Close the progress bar context, if one was opened."""
        if self._bar_ctx is None:
            return
        try:
            self._bar_ctx.__exit__(None, None, None)
        except Exception:  # noqa: BLE001 — see guard rationale below
            # Intentional silent guard: closing a click progress bar is a
            # cosmetic UI teardown — a failure here has no effect on the
            # index result and would only add noise to surface.
            pass


def _compute_graph_signature(G) -> dict | None:
    """Cheap structural signature of *G* for cluster-cache gating.

    Captures node count, edge count, and the IDs of the top-N highest
    degree nodes (sorted). When all three match the persisted
    signature on the previous run AND the previous cluster table is
    non-empty, the Louvain pass can be skipped — its output is still
    valid for this graph topology.

    We deliberately avoid hashing the full edge list: on 17K
    symbols / 17K edges this method runs in <50ms (top-N partial
    sort) versus ~3-11s for Louvain. The top-N IDs catch most
    meaningful structural changes (any new high-fan symbol reshapes
    community membership).
    """
    if G is None or len(G) == 0:
        return None
    try:
        n = G.number_of_nodes()
        m = G.number_of_edges()
        # Top-N high-degree nodes — N=64 is enough to detect "anything
        # interesting reshuffled" without paying a full sort.
        top_n = 64
        # Use total degree (in + out) so direction-flips also register.
        degs = [(node, G.in_degree(node) + G.out_degree(node)) for node in G.nodes()]
        degs.sort(key=lambda p: (-p[1], p[0]))
        top_ids = sorted(int(p[0]) for p in degs[:top_n])
        return {"n": int(n), "m": int(m), "top": top_ids}
    except Exception:  # noqa: BLE001 -- signature is a best-effort cache key; any failure skips it
        return None


def _previous_cluster_signature(conn) -> dict | None:
    """Read the most recent persisted cluster signature, or None.

    Pulled from the ``notes`` JSON of the latest ``index_manifest``
    row under the ``cluster_signature`` key. Tolerant of all the
    shapes the manifest might be in (missing table, no rows, notes
    not JSON, key absent).
    """
    try:
        from roam.index.manifest import latest_manifest

        prev = latest_manifest(conn)
    except Exception:  # noqa: BLE001 -- tolerant of missing table / no rows / import failure
        return None
    if not prev:
        return None
    notes_raw = prev.get("notes")
    if not notes_raw:
        return None
    try:
        import json as _json

        notes = _json.loads(notes_raw)
    except (ValueError, TypeError):
        return None
    sig = notes.get("cluster_signature") if isinstance(notes, dict) else None
    if not isinstance(sig, dict):
        return None
    return sig


def _has_existing_clusters(conn) -> bool:
    """Return True if the clusters table has at least one row."""
    try:
        row = conn.execute("SELECT 1 FROM clusters LIMIT 1").fetchone()
        return row is not None
    except Exception:  # noqa: BLE001 -- missing/locked table means "no existing clusters"
        return False


class Indexer:
    """Orchestrates the full indexing pipeline."""

    _compute_graph_signature = staticmethod(_compute_graph_signature)

    def __init__(self, project_root: Path | None = None):
        if project_root is None:
            project_root = find_project_root()
        self.root = Path(project_root).resolve()
        self._quiet = False
        self._progress_bar = True
        self.summary: dict | None = None
        self._parse_issue_paths: dict[Path, str] = {}
        self._phase5_cache = _Phase5SourceCache()
        self._js_package_scopes: dict[str, list[str] | None] = {}
        self._math_signals_retry: set[str] = set()

    def _log(self, msg: str):
        """Log a message to stderr, respecting quiet mode."""
        if not self._quiet:
            sys.stderr.write(f"{msg}\n")
            sys.stderr.flush()

    @memo_lookup_scope()
    def run(
        self,
        force: bool = False,
        verbose: bool = False,
        include_excluded: bool = False,
        quiet: bool = False,
        progress_bar: bool = True,
        light: bool = False,
    ) -> bool:
        """Run the indexing pipeline.

        Args:
            force: If True, re-index all files. Otherwise, only changed files.
            verbose: If True, show detailed warnings during indexing.
            include_excluded: If True, skip .roamignore / config / built-in
                exclusion filtering.
            quiet: If True, suppress all progress output to stderr.
            progress_bar: If True (default), show progress bars for file
                processing. Set to False in non-TTY environments.
            light: If True, refresh symbols + edges (parse + resolve) but skip
                the O(repo) metric phases (graph metrics, git history, effects/
                taint, health/load, search indexes). The changed files' metric
                values + the search index stay stale until the next full run;
                the graph structure is correct. Use for a fast post-edit
                reindex (e.g. `roam verify`) where only symbols/edges are read.
        """
        # Parse-error counters are module state and the corpus verdict reads
        # them to decide an exit code. Zero them per run, or an in-process
        # caller (test suite, MCP server) inherits the previous run's count
        # and refuses an index that is actually fine.
        from roam.index.parser import reset_parse_errors

        reset_parse_errors()
        self._parse_issue_paths.clear()

        global _quiet_mode
        self._quiet = quiet
        self._progress_bar = progress_bar
        _quiet_mode = quiet
        self._log(f"Indexing {self.root}")

        # Lock file to prevent concurrent indexing
        lock_path = get_index_lock_path(self.root)
        claim = _claim_index_lock(lock_path)
        if claim is None:
            return False
        # Bind the marker to the exact store whose lock we just claimed. A
        # second directory resolution here is unnecessary I/O before finally.
        state_path = lock_path.with_name(INDEX_STATE_NAME)
        effective_force = force or claim.recovery_required
        effective_light = light and not claim.recovery_required
        if claim.recovery_required:
            self._log(
                "Interrupted index ownership was recovered; running a full forced rebuild "
                f"before completion ({claim.recovery_reason})."
            )
        parse_issue_token = active_parse_issues.set(self._parse_issue_paths)
        try:
            # Publish the lifecycle marker before the first database mutation.
            # A killed process leaves ``in_progress`` behind, allowing every
            # consumer-side ensure_index() call to distinguish a resumable,
            # partial SQLite file from a completed index. Atomic replacement
            # prevents a torn marker from being mistaken for completion.
            atomic_write_text(
                state_path,
                _serialize_index_state("in_progress", claim.owner),
                durable=True,
            )
            # Re-prove both sides of the ownership join immediately before
            # the first SQLite mutation. A missing/replaced lock pathname or
            # a changed marker fails closed without touching the database.
            state_kind, state_owner = _decode_index_state(_read_control_text(state_path))
            if not _claim_still_owned(claim) or state_kind != "in_progress" or state_owner != claim.owner:
                raise RuntimeError("index ownership changed before database mutation")
            self._do_run(
                effective_force,
                verbose=verbose,
                include_excluded=include_excluded,
                light=effective_light,
            )
            _establish_sqlite_durability(self.root)
            if not _claim_still_owned(claim):
                raise RuntimeError("index ownership changed before completion publication")
            atomic_write_text(
                state_path,
                _serialize_index_state("complete", claim.owner),
                durable=True,
            )
            return True
        except KeyboardInterrupt:
            # graceful Ctrl-C: drop the lock so the user can
            # rerun without manual cleanup. Periodic commits in
            # _advance_processing_progress mean we keep what's been
            # processed; the indexer is incremental and resumes safely.
            self._log("Indexing interrupted. Lock released; rerun `roam index` to resume.")
            raise
        finally:
            active_parse_issues.reset(parse_issue_token)
            _quiet_mode = False
            _release_index_lock(claim)

    def _extract_file_refs(
        self,
        rel_path,
        full_path,
        language,
        source,
        symbols,
        tree,
        parsed_source,
        extractor,
        all_references,
        verbose,
    ):
        """Extract references from a single file (calls, imports, inheritance)."""
        refs = extract_references(tree, parsed_source, rel_path, extractor)
        for ref in refs:
            ref["source_file"] = rel_path
        all_references.extend(refs)

        # Vue template scanning
        if rel_path.endswith(".vue"):
            tpl_result = extract_vue_template(source if isinstance(source, bytes) else b"")
            if tpl_result:
                tpl_content, tpl_start_line = tpl_result
                known_names = {s["name"] for s in symbols} if symbols else set()
                tpl_refs = scan_template_references(
                    tpl_content,
                    tpl_start_line,
                    known_names,
                    rel_path,
                )
                all_references.extend(tpl_refs)

        # Generic supplement: inheritance refs Tier 1 extractors may miss
        if not isinstance(extractor, GenericExtractor) and language and tree is not None:
            try:
                generic = GenericExtractor(language=language)
                generic_refs = generic.extract_references(tree, parsed_source, rel_path)
                local_classes = getattr(extractor, "local_class_lines", ())
                for ref in generic_refs:
                    # The Python extractor has already resolved or rejected this lexical base.
                    if ref.get("kind") == "inherits" and ref.get("line") in local_classes:
                        continue
                    if ref.get("kind") in ("inherits", "implements", "uses_trait"):
                        ref["source_file"] = rel_path
                        all_references.append(ref)
            except Exception as e:
                if verbose:
                    self._log(f"  Warning: generic extractor failed for {rel_path}: {e}")

    def _read_index_source(self, full_path: Path, rel_path: str, verbose: bool) -> _SourceSnapshot | None:
        # Prefetched cache hit (parallel I/O prefetch).
        cache = getattr(self, "_source_cache", None)
        if cache is not None and rel_path in cache:
            return cache.pop(rel_path)
        try:
            return _SourceSnapshot.read(full_path)
        except OSError as e:
            if verbose:
                self._log(f"  Warning: Could not read {rel_path}: {e}")
            return None

    def _prefetch_sources(self, files_to_process, verbose: bool) -> None:
        """Pre-read source bytes and their metadata into memory in parallel.

        On-by-default since W404 (W396 in the perf memo); opt-OUT via
        ``ROAM_PARALLEL_INDEX=0`` (or ``false``/``no``). File I/O dominates
        on cold caches (network drives, OneDrive, etc.). A thread pool
        eliminates that wait without touching the (serial) DB write path.
        Snapshots are stored on ``self._source_cache`` and consumed by
        ``_read_index_source`` so the rest of the pipeline is unchanged.
        """
        if os.environ.get("ROAM_PARALLEL_INDEX", "1").strip().lower() in {"0", "false", "no"}:
            return
        from concurrent.futures import ThreadPoolExecutor

        def _read(rel_path: str) -> tuple[str, _SourceSnapshot | None]:
            full_path = self.root / rel_path
            try:
                return rel_path, _SourceSnapshot.read(full_path)
            except OSError:
                return rel_path, None

        max_workers = min(32, (os.cpu_count() or 4) * 2)
        cache: dict[str, _SourceSnapshot] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            for rel_path, data in ex.map(_read, list(files_to_process)):
                if data is not None:
                    cache[rel_path] = data
        self._source_cache = cache
        if verbose:
            self._log(f"  Prefetched {len(cache)} source files in parallel")

    def _insert_file_record(
        self,
        conn,
        rel_path: str,
        language: str | None,
        source: bytes,
        mtime: float | None,
        *,
        hash_input: bytes | None = None,
    ) -> int | None:
        line_count = _count_lines(source)
        complexity = _compute_complexity(source)
        fhash = hashlib.sha256(source if hash_input is None else hash_input).hexdigest()
        content_head = source[:2048].decode("utf-8", errors="replace") if source else None
        file_role = classify_file(rel_path, content_head)

        conn.execute(
            "INSERT INTO files (path, language, file_role, hash, mtime, line_count) VALUES (?, ?, ?, ?, ?, ?)",
            (rel_path, language, file_role, fhash, mtime, line_count),
        )
        row = conn.execute("SELECT last_insert_rowid()").fetchone()
        if not row:
            self._log(f"  Warning: Failed to insert file record for {rel_path}")
            return None

        file_id = row[0]
        conn.execute(
            "INSERT OR REPLACE INTO file_stats (file_id, complexity) VALUES (?, ?)",
            (file_id, complexity),
        )
        return file_id

    def _extractor_for_file(self, get_extractor, lang, rel_path: str, verbose: bool):
        if get_extractor is None or lang is None:
            return None
        try:
            return get_extractor(lang)
        except Exception as e:
            if verbose:
                self._log(f"  Warning: No extractor for {lang}: {e}")
            return None

    def _compute_symbol_metrics(
        self, conn, file_id, tree, parsed_source, rel_path: str, compute_complexity_fn, verbose: bool
    ) -> None:
        if tree is None:
            return
        if compute_complexity_fn is None:
            self._math_signals_retry.add(rel_path)
            return
        try:
            compute_complexity_fn(conn, file_id, tree, parsed_source)
        except Exception as e:
            self._math_signals_retry.add(rel_path)
            if verbose:
                self._log(f"  Warning: complexity analysis failed for {rel_path}: {e}")

    def _process_single_file(
        self,
        conn,
        rel_path,
        get_extractor,
        compute_complexity_fn,
        all_symbol_rows,
        all_references,
        verbose,
    ) -> int | None:
        full_path = self.root / rel_path
        language = detect_language(rel_path)
        snapshot = self._read_index_source(full_path, rel_path, verbose)
        if snapshot is None:
            if language is not None:
                record_parse_issue(full_path, "unreadable")
            return None

        source = snapshot.data
        tree, parsed_source, lang = parse_file(full_path, language, source=source)
        # A table's mtime alone says nothing about a method stored in its
        # separate memo. Hash the exact pair parsed and require a content check.
        paired = language == "foxpro" and full_path.suffix.lower() in FOXPRO_MEMO_SUFFIXES
        file_id = self._insert_file_record(
            conn,
            rel_path,
            language,
            source,
            None if paired else snapshot.stable_mtime(full_path),
            hash_input=parsed_source if paired else None,
        )
        if file_id is None:
            return None
        if tree is None and parsed_source is None:
            return file_id

        # W440: retain (raw_source_bytes, tree) for Phase 5 (effects + taint)
        # so they don't re-read+re-parse every file on disk. Bounded by
        # ROAM_PHASE5_CACHE_MAX_BYTES (default 512MB); when the cap is hit
        # the cache stops growing and Phase 5 falls back to disk I/O for the
        # remainder, preserving correctness on giant repos.
        self._phase5_cache.capture(rel_path, source, tree)

        # A JS script still belongs to the component. Use the same SFC
        # extractor as historical comparisons, including template-only files.
        extractor = self._extractor_for_file(get_extractor, language or lang, rel_path, verbose)
        if extractor is None:
            return file_id

        symbols = extract_symbols(tree, parsed_source, rel_path, extractor)
        # A6: stamp the extractor's class-level VERSION onto every row so
        # consumers can detect drift between the indexed shape and the
        # current extractor implementation. ``getattr`` keeps third-party
        # plugin extractors that pre-date the VERSION attribute working
        # (NULL column = treat as 1.0.0-compatible).
        extractor_version = getattr(type(extractor), "VERSION", None)
        _store_symbols(conn, file_id, rel_path, symbols, all_symbol_rows, extractor_version)
        self._compute_symbol_metrics(conn, file_id, tree, parsed_source, rel_path, compute_complexity_fn, verbose)
        self._extract_file_refs(
            rel_path,
            full_path,
            language,
            source,
            symbols,
            tree,
            parsed_source,
            extractor,
            all_references,
            verbose,
        )
        return file_id

    def _process_files(self, conn, files_to_process, get_extractor, compute_complexity_fn, verbose):
        """Parse, extract symbols, and store per-file data. Returns (all_symbol_rows, all_references, file_id_by_path)."""
        all_symbol_rows = {}
        all_references = []
        file_id_by_path = {}
        total = len(files_to_process)
        self._prefetch_sources(files_to_process, verbose)
        progress = _ProcessingProgress(self._progress_bar, self._quiet, self._log)
        progress.begin_processing(total)

        try:
            for i, rel_path in enumerate(files_to_process, 1):
                progress.advance_processing(conn, i, total)
                file_id = self._process_single_file(
                    conn,
                    rel_path,
                    get_extractor,
                    compute_complexity_fn,
                    all_symbol_rows,
                    all_references,
                    verbose,
                )
                if file_id is not None:
                    file_id_by_path[rel_path] = file_id
        finally:
            progress.finish_processing()

        return all_symbol_rows, all_references, file_id_by_path

    @staticmethod
    def _find_affected_neighbor_files(conn, changed_file_ids):
        """Find file IDs of unchanged files that had edges into changed files.

        When a changed file's symbols are deleted (CASCADE), edges FROM
        other files TO those symbols are also deleted.  We need to re-extract
        references from those "affected neighbor" files to re-establish edges
        pointing to the new symbols.

        Returns a set of file_ids (excluding the changed files themselves).
        """
        if not changed_file_ids:
            return set()

        changed_set = set(changed_file_ids)

        # Use source_file_id if available (v11+ databases)
        has_source_file_id = False
        try:
            row = conn.execute("SELECT source_file_id FROM edges LIMIT 1").fetchone()
            has_source_file_id = row is not None and row["source_file_id"] is not None
        except Exception:  # noqa: BLE001 — see capability-probe rationale below
            # Intentional capability probe: a failed SELECT means the column
            # is absent (pre-v11 DB). `has_source_file_id` stays False and the
            # slow-path branch runs — expected absence, not a broken state.
            pass

        affected = set()
        ph = ",".join("?" for _ in changed_file_ids)

        if has_source_file_id:
            # Fast path: edges already track source_file_id
            rows = conn.execute(
                f"SELECT DISTINCT e.source_file_id "
                f"FROM edges e "
                f"JOIN symbols s_tgt ON e.target_id = s_tgt.id "
                f"WHERE s_tgt.file_id IN ({ph}) "
                f"AND e.source_file_id NOT IN ({ph})",
                changed_file_ids + changed_file_ids,
            ).fetchall()
            affected = {r[0] for r in rows if r[0] is not None}
        else:
            # Fallback for pre-v11 databases: derive source file from source symbol
            rows = conn.execute(
                f"SELECT DISTINCT s_src.file_id "
                f"FROM edges e "
                f"JOIN symbols s_src ON e.source_id = s_src.id "
                f"JOIN symbols s_tgt ON e.target_id = s_tgt.id "
                f"WHERE s_tgt.file_id IN ({ph}) "
                f"AND s_src.file_id NOT IN ({ph})",
                changed_file_ids + changed_file_ids,
            ).fetchall()
            affected = {r[0] for r in rows}

        # Side-effect imports and symbol-free barrels have file edges only.
        module_importers = batched_in(
            conn,
            "SELECT DISTINCT source_file_id FROM file_edges WHERE target_file_id IN ({ph}) AND symbol_count = 0",
            changed_file_ids,
        )
        affected.update(row[0] for row in module_importers)
        return affected - changed_set

    def _re_extract_affected(self, conn, affected_file_ids, get_extractor, all_references, verbose):
        """Re-extract references from only the affected neighbor files.

        These are files whose edges into changed files were CASCADE-deleted.
        We surgically delete their remaining edges and re-extract references
        so they can be re-resolved against the updated symbol table.
        """
        if not affected_file_ids:
            return

        # Map file_id -> path for affected files
        ph = ",".join("?" for _ in affected_file_ids)
        fid_list = list(affected_file_ids)
        rows = conn.execute(f"SELECT id, path FROM files WHERE id IN ({ph})", fid_list).fetchall()
        affected_paths = {r["id"]: r["path"] for r in rows}

        self._log(f"Re-extracting references from {len(affected_paths)} affected neighbor files...")

        # Delete edges originating from affected files (they'll be rebuilt)
        conn.execute(f"DELETE FROM edges WHERE source_file_id IN ({ph})", fid_list)
        # Also delete file_edges from affected files
        conn.execute(f"DELETE FROM file_edges WHERE source_file_id IN ({ph})", fid_list)

        for fid, rel_path in affected_paths.items():
            self._re_extract_single_file(
                rel_path,
                self.root / rel_path,
                get_extractor,
                all_references,
                verbose,
            )

    def _re_extract_single_file(
        self,
        rel_path: str,
        full_path: Path,
        get_extractor,
        all_references,
        verbose,
    ) -> None:
        """Rebuild references for one affected neighbor while tolerating per-file failures.

        Mirrors the extraction half of the full-index single-file pipeline without
        re-inserting symbols or file records (the file itself did not change).
        """
        language = detect_language(rel_path)
        tree, parsed_source, lang = parse_file(full_path, language)
        if tree is None and parsed_source is None:
            return

        extractor = self._extractor_for_file(get_extractor, language or lang, rel_path, verbose)
        if extractor is None:
            return

        try:
            symbols = extractor.extract_symbols(tree, parsed_source, rel_path)
        except Exception as e:
            symbols = []
            if verbose:
                self._log(f"  Warning: re-extract symbols failed for {rel_path}: {e}")

        # Read raw source for Vue template scanning
        raw_source = None
        if rel_path.endswith(".vue"):
            raw_source = read_source(full_path)

        self._extract_file_refs(
            rel_path,
            full_path,
            language,
            raw_source or b"",
            symbols,
            tree,
            parsed_source,
            extractor,
            all_references,
            verbose,
        )

    def _reset_index_for_force(self, force: bool) -> list[dict]:
        if not force:
            return []
        db_path = get_db_path(self.root)
        if not db_path.exists():
            return []

        saved_annotations = _backup_annotations(db_path)
        db_path.unlink()
        for suffix in ("-wal", "-shm"):
            wal = db_path.parent / (db_path.name + suffix)
            if wal.exists():
                wal.unlink()
        return saved_annotations

    def _resolve_and_store_edges(self, conn, all_references, all_symbol_rows, file_id_by_path) -> None:
        # Phase header is emitted by ``_do_run`` via ``_begin_phase``; the
        # per-method log only emits result counts now to avoid duplicate
        # "Resolving references..." lines under inline-progress mode.
        symbols_by_name: dict[str, list[dict]] = {}
        modules = {}
        for sym in all_symbol_rows.values():
            if sym.get("parent_id") and sym["file_path"].endswith((".py", ".pyi")):
                # Declarations under a function, including members of its local classes,
                # cannot be the target of an unrelated file's bare-name fallback.
                owner = all_symbol_rows.get(sym["parent_id"])
                visited = set()
                while owner is not None and owner["id"] not in visited:
                    visited.add(owner["id"])
                    if owner["kind"] in {"function", "method", "property", "validator"}:
                        sym["is_python_local"] = True
                        break
                    owner = all_symbol_rows.get(owner.get("parent_id"))
            if sym["kind"] == "module" and sym["name"] == "<module>":
                modules[sym["file_path"]] = sym
            else:
                symbols_by_name.setdefault(sym["name"], []).append(sym)

        def module_source(path):
            file_id = file_id_by_path.get(path)
            if file_id is None:
                return None
            if path not in modules:
                qualified_name = f"{path}::<module>"
                cursor = conn.execute(
                    "INSERT INTO symbols (file_id, name, qualified_name, kind, line_start, visibility, is_exported) "
                    "VALUES (?, '<module>', ?, 'module', 1, 'private', 0)",
                    (file_id, qualified_name),
                )
                symbol = {
                    "id": cursor.lastrowid,
                    "file_id": file_id,
                    "file_path": path,
                    "name": "<module>",
                    "qualified_name": qualified_name,
                    "kind": "module",
                    "line_start": 1,
                    "line_end": None,
                    "is_exported": False,
                }
                modules[path] = symbol
                all_symbol_rows[symbol["id"]] = symbol
            return modules[path]

        module_imports: dict[tuple[str, str], str] = {}
        symbol_edges = resolve_references(
            all_references,
            symbols_by_name,
            file_id_by_path,
            project_root=self.root,
            module_source=module_source,
            module_imports_out=module_imports,
            package_scopes=self._js_package_scopes,
        )
        conn.executemany(
            "INSERT INTO edges (source_id, target_id, kind, line, source_file_id) VALUES (?, ?, ?, ?, ?)",
            [(e["source_id"], e["target_id"], e["kind"], e["line"], e.get("source_file_id")) for e in symbol_edges],
        )
        self._log(f"  {_format_count(len(symbol_edges))} symbol edges")

        self._log("Building file-level edges...")
        file_edges = build_file_edges(symbol_edges, all_symbol_rows, module_imports, file_id_by_path)
        conn.executemany(
            "INSERT INTO file_edges (source_file_id, target_file_id, kind, symbol_count) VALUES (?, ?, ?, ?)",
            [(fe["source_file_id"], fe["target_file_id"], fe["kind"], fe["symbol_count"]) for fe in file_edges],
        )
        self._log(f"  {_format_count(len(file_edges))} file edges")

    @staticmethod
    def _has_existing_graph_metrics(conn) -> bool:
        """Return True if the graph_metrics table has at least one row."""
        try:
            return conn.execute("SELECT 1 FROM graph_metrics LIMIT 1").fetchone() is not None
        except Exception:  # noqa: BLE001 -- missing/locked table means "no existing metrics"
            return False

    def _compute_graph_metrics(self, conn, force: bool = False):
        (
            build_symbol_graph,
            _store_metrics,
            _detect_clusters,
            _label_clusters,
            _store_clusters,
        ) = _try_import_graph()
        G = None
        if build_symbol_graph is None:
            self._log("Skipping graph metrics (module not available)")
            return G, _detect_clusters, _label_clusters, _store_clusters

        # Phase header emitted by _begin_phase in _do_run.
        try:
            G = build_symbol_graph(conn)
            # pagerank + centrality depend ONLY on graph topology. When the
            # graph signature (n, m, top-degree nodes) matches the previous run
            # and the table is already populated, the stored metrics are still
            # valid — skip the ~26s recompute. Mirrors the Louvain cluster-cache
            # gate (_run_clustering); shares the same persisted signature so a
            # topology-unchanged reindex (e.g. a no-op or comment-only edit)
            # skips both. --force always recomputes.
            live_sig = _compute_graph_signature(G)
            self._cluster_signature = live_sig
            prev_sig = _previous_cluster_signature(conn) if not force else None
            if (
                live_sig is not None
                and prev_sig is not None
                and prev_sig.get("n") == live_sig["n"]
                and prev_sig.get("m") == live_sig["m"]
                and list(prev_sig.get("top") or ()) == live_sig["top"]
                and self._has_existing_graph_metrics(conn)
            ):
                metric_count = conn.execute("SELECT COUNT(*) FROM graph_metrics").fetchone()[0]
                self._log(
                    f"  cached: graph signature unchanged "
                    f"({live_sig['n']} nodes, {live_sig['m']} edges) "
                    f"— reusing metrics for {_format_count(metric_count)} symbols; "
                    f"pass --force to recompute"
                )
                self._record_step("graph_metrics", "ok:cached")
                return G, _detect_clusters, _label_clusters, _store_clusters
            _store_metrics(conn, G)
            metric_count = conn.execute("SELECT COUNT(*) FROM graph_metrics").fetchone()[0]
            self._log(f"  Metrics for {_format_count(metric_count)} symbols")
        except Exception as e:
            self._log(f"  Graph metrics failed: {e}")
        return G, _detect_clusters, _label_clusters, _store_clusters

    def _run_post_resolvers(self, conn) -> None:
        """Run the framework post-resolution passes in pipeline order.

        Each pass runs in isolation: a failure (e.g. an optional resolver
        module that is missing or raises) is logged and recorded as a failed
        step but does not abort the remaining passes or the rest of the run.
        """
        # Order matters: django/pytest/registry run before laravel, matching
        # the historical call sequence in _do_run.
        specs = [
            _PostResolverSpec(
                "roam.index.django_post",
                "resolve_all_django",
                (),
                {"quiet": True},
                "django_post_resolver",
                "Django post-resolver",
                _fmt_django_resolver,
            ),
            _PostResolverSpec(
                "roam.index.pytest_fixtures",
                "resolve_pytest_fixtures",
                (),
                {},
                "pytest_fixture_resolver",
                "pytest fixture resolver",
                _make_edge_count_formatter("pytest fixtures", "dependency edge(s)"),
            ),
            _PostResolverSpec(
                "roam.index.registry_dispatch",
                "resolve_registry_dispatch",
                (),
                {"root": self.root},
                "registry_dispatch_resolver",
                "registry-dispatch resolver",
                _make_edge_count_formatter("registry dispatch", "edge(s)"),
            ),
            _PostResolverSpec(
                "roam.index.laravel_post",
                "resolve_laravel_dispatch",
                (self.root,),
                {},
                "laravel_post_resolver",
                "Laravel post-resolver",
                _make_edge_count_formatter("Laravel dispatch", "edge(s)"),
            ),
        ]
        for spec in specs:
            self._run_one_post_resolver(conn, spec)

    def _run_one_post_resolver(self, conn, spec: _PostResolverSpec) -> None:
        start = time.monotonic()
        try:
            module = importlib.import_module(spec.module)
            resolver = getattr(module, spec.attr)
            result = resolver(conn, *spec.extra_args, **spec.extra_kwargs)
            message = spec.format(result)
            if message:
                self._log(f"  {message}")
            self._record_step(
                spec.step,
                "ok",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
        except Exception as e:
            self._log(f"  {spec.skip_label} skipped: {e}")
            self._record_step(
                spec.step,
                f"failed:{type(e).__name__}",
                error=str(e),
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

    def _record_step(
        self,
        step: str,
        status: str,
        *,
        error: str | None = None,
        duration_ms: float | None = None,
    ) -> None:
        """Track which sub-step succeeded / failed / was skipped.

        ROADMAP A8 (W82): the indexer runs ~12 sub-steps with try/except
        log-and-continue. Without per-step status, ``roam doctor``
        can't tell "your index is missing taint analysis because
        that step failed" from "everything ran cleanly." The
        step-completion record lets the doctor surface specific
        degraded-mode signals.

        Persisted via ``_record_manifest`` into the dedicated
        ``index_manifest.steps_status`` JSON column (migration seq 52).

        Status grammar (free-form but conventional):

        * ``"ok"`` — step ran cleanly.
        * ``"ok:cached"`` — short-circuited because the inputs hadn't
          changed (e.g. Louvain cache hit). Still a "succeeded" state.
        * ``"skipped:<reason>"`` — step was deliberately not run
          (module missing, no graph to operate on).
        * ``"failed:<ExceptionClass>"`` — step ran but raised. The
          exception class name is folded into the status so doctor
          can name what went wrong without parsing the error blob.

        Args:
            step: stable step identifier (``"clustering"``,
                ``"taint_analysis"`` …). Used by doctor for advisory text.
            status: one of the patterns above.
            error: optional error message excerpt. Trimmed to 200 chars
                so a single huge stack-trace can't bloat the manifest.
            duration_ms: optional wall-clock duration for the step. Lets
                doctor surface "clustering took 18s on the last run".
        """
        # Initialise lazily — keeps __init__ untouched.
        if not hasattr(self, "_step_status") or self._step_status is None:
            self._step_status = {}
        entry: dict = {"status": status}
        if error:
            # Cap excerpt length so a giant stack trace can't bloat the
            # manifest. 200 chars is enough to convey "what failed".
            entry["error_excerpt"] = str(error)[:200]
        if duration_ms is not None:
            entry["duration_ms"] = round(float(duration_ms), 2)
        self._step_status[step] = entry

    @contextlib.contextmanager
    def _step(self, name: str):
        """Time + record one sub-step.

        Use when you have a step body that needs uniform success / failure
        bookkeeping. On exception, records ``failed:<ExceptionClass>`` with
        an error excerpt and re-raises. On clean exit, records ``ok``
        unless the caller has overridden it (``note_skipped`` /
        ``note_ok_cached``)::

            with self._step("clustering") as step_ctx:
                if cached:
                    step_ctx.note_ok_cached()
                    return
                detect_clusters(G)
        """
        start = time.monotonic()

        class _StepRecorder:
            __slots__ = ("status", "error")

            def __init__(self):
                self.status: str | None = None
                self.error: str | None = None

            def note_ok(self):
                self.status = "ok"

            def note_ok_cached(self):
                self.status = "ok:cached"

            def note_skipped(self, reason: str):
                self.status = f"skipped:{reason}"

            def note_failed(self, exc: BaseException):
                self.status = f"failed:{type(exc).__name__}"
                self.error = str(exc)

        rec = _StepRecorder()
        try:
            yield rec
        except Exception as exc:
            rec.note_failed(exc)
            elapsed_ms = (time.monotonic() - start) * 1000.0
            self._record_step(name, rec.status, error=rec.error, duration_ms=elapsed_ms)
            raise
        else:
            if rec.status is None:
                rec.note_ok()
            elapsed_ms = (time.monotonic() - start) * 1000.0
            self._record_step(name, rec.status, error=rec.error, duration_ms=elapsed_ms)

    def _run_git_analysis(self, conn, *, force: bool = False) -> None:
        analyze_git = _try_import_git_stats()
        if analyze_git is None:
            self._log("Skipping git analysis (module not available)")
            self._record_step("git_analysis", "skipped:module_missing")
            return

        # Phase header emitted by _begin_phase in _do_run.
        start = time.monotonic()
        try:
            if force:
                analyze_git(conn, self.root, force=True)
            else:
                analyze_git(conn, self.root)
            self._record_step(
                "git_analysis",
                "ok",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
        except Exception as e:
            self._log(f"  Git analysis failed: {e}")
            self._record_step(
                "git_analysis",
                f"failed:{type(e).__name__}",
                error=str(e),
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

    def _run_clustering(
        self,
        conn,
        G,
        detect_clusters,
        label_clusters,
        store_clusters,
        force: bool = False,
    ) -> None:
        if detect_clusters is None or G is None:
            self._log("Skipping clustering (module not available)")
            self._record_step("clustering", "skipped:module_missing" if detect_clusters is None else "skipped:no_graph")
            return

        # Cache the live graph signature so _record_manifest can persist
        # it whether we ran Louvain or skipped it.
        live_sig = _compute_graph_signature(G)
        self._cluster_signature = live_sig

        if not force and live_sig is not None:
            prev_sig = _previous_cluster_signature(conn)
            if (
                prev_sig is not None
                and prev_sig.get("n") == live_sig["n"]
                and prev_sig.get("m") == live_sig["m"]
                and list(prev_sig.get("top") or ()) == live_sig["top"]
                and _has_existing_clusters(conn)
            ):
                self._log("Computing clusters...")
                # W985-incremental: cluster-cache log already names the
                # source-of-truth (graph signature) + counts (nodes/edges).
                # Add the ``--force`` opt-out to match the W985-followup
                # canonical shape so an operator who expects fresh Louvain
                # labels (e.g. after editing cluster heuristics) can see the
                # opt-out without grepping the source.
                self._log(
                    f"  cached: graph signature unchanged "
                    f"({live_sig['n']} nodes, {live_sig['m']} edges) "
                    f"— skipping Louvain; pass --force to re-cluster anyway"
                )
                self._record_step("clustering", "ok:cached")
                return

        self._log("Computing clusters...")
        start = time.monotonic()
        try:
            cluster_map = detect_clusters(G)
            labels = label_clusters(cluster_map, conn)
            store_clusters(conn, cluster_map, labels)
            self._log(f"  {len(set(cluster_map.values()))} clusters")
            self._record_step(
                "clustering",
                "ok",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
        except Exception as e:
            self._log(f"  Clustering failed: {e}")
            self._record_step(
                "clustering",
                f"failed:{type(e).__name__}",
                error=str(e),
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

    def _run_effect_analysis(self, conn, G, changed_paths=None) -> None:
        effects_fn = _try_import_effects()
        if effects_fn is None:
            self._record_step("effect_analysis", "skipped:module_missing")
            return

        # Phase header emitted by _begin_phase in _do_run (effects + taint share phase 5).
        start = time.monotonic()
        try:
            # W440: hand Phase 2's (source, tree) cache to Phase 5 so it
            # doesn't re-open + re-parse every file. ``source_cache`` is
            # backwards-compatible (default None → original disk-read path).
            source_cache = self._phase5_cache.for_handoff()
            # Incremental: only changed files are re-classified; unchanged
            # files reuse their stored direct effects (changed_paths=None on a
            # full / --force run re-classifies everything).
            effects_fn(conn, self.root, G, source_cache=source_cache, changed_paths=changed_paths)
            effect_count = conn.execute("SELECT COUNT(*) FROM symbol_effects").fetchone()[0]
            if effect_count:
                self._log(f"  {_format_count(effect_count)} effects classified")
            self._record_step(
                "effect_analysis",
                "ok",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
        except Exception as e:
            self._log(f"  Effect analysis failed: {e}")
            self._record_step(
                "effect_analysis",
                f"failed:{type(e).__name__}",
                error=str(e),
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

    def _run_taint_analysis(self, conn, G) -> None:
        taint_fn = _try_import_taint()
        if taint_fn is None:
            self._record_step("taint_analysis", "skipped:module_missing")
            return

        # Phase header emitted by _begin_phase in _do_run (effects + taint share phase 5).
        start = time.monotonic()
        try:
            # W440: same source cache as effects, fed from Phase 2 parses.
            source_cache = self._phase5_cache.for_handoff()
            taint_fn(conn, self.root, G, source_cache=source_cache)
            taint_count = conn.execute("SELECT COUNT(*) FROM taint_findings").fetchone()[0]
            if taint_count:
                self._log(f"  {_format_count(taint_count)} taint findings")
            self._record_step(
                "taint_analysis",
                "ok",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
        except Exception as e:
            self._log(f"  Taint analysis failed: {e}")
            self._record_step(
                "taint_analysis",
                f"failed:{type(e).__name__}",
                error=str(e),
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

    def _compute_health_and_load(self, conn, G) -> None:
        self._log("Computing health scores...")
        start = time.monotonic()
        try:
            _compute_file_health_scores(conn, G)
            self._record_step(
                "health_scores",
                "ok",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
        except Exception as e:
            self._log(f"  Health score computation failed: {e}")
            self._record_step(
                "health_scores",
                f"failed:{type(e).__name__}",
                error=str(e),
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

        self._log("Computing cognitive load...")
        start = time.monotonic()
        try:
            _compute_cognitive_load(conn)
            self._record_step(
                "cognitive_load",
                "ok",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
        except Exception as e:
            self._log(f"  Cognitive load computation failed: {e}")
            self._record_step(
                "cognitive_load",
                f"failed:{type(e).__name__}",
                error=str(e),
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

    def _restore_or_relink_annotations(self, conn, force: bool, saved_annotations: list[dict]) -> None:
        if force and saved_annotations:
            self._log("Restoring annotations...")
            try:
                _restore_annotations(conn, saved_annotations)
            except Exception as e:
                self._log(f"  Annotation restore failed: {e}")
            return

        if not force:
            try:
                _relink_annotations(conn)
            except Exception as exc:
                # Loud-fallback per CLAUDE.md §"Make fallback chains loud" —
                # incremental reindex relinks annotations to new symbol IDs;
                # a silent failure here is the W324 "annotations relink on
                # reindex" degraded-resolution path. Surface the lineage.
                log_swallowed("index.indexer:restore_or_relink:incremental", exc)

    def _build_search_indexes(self, conn, force: bool = False) -> None:
        # Phase header emitted by _begin_phase in _do_run.
        # ``force=True`` (passed when the user ran ``roam index --rebuild``)
        # triggers a full DELETE+INSERT in build_fts_index. Default is
        # incremental: FTS5 is diffed against symbols and only the
        # delta is applied (R9.B7).
        try:
            from roam.search.index_embeddings import build_fts_index, fts5_available

            build_fts_index(conn, project_root=self.root, force=force)
            if fts5_available(conn):
                fts_count = conn.execute("SELECT COUNT(*) FROM symbol_fts").fetchone()[0]
                self._log(f"  FTS5 index for {_format_count(fts_count)} symbols")
            else:
                tfidf_count = conn.execute("SELECT COUNT(*) FROM symbol_tfidf").fetchone()[0]
                self._log(f"  TF-IDF vectors for {_format_count(tfidf_count)} symbols (FTS5 unavailable)")
            try:
                onnx_count = conn.execute("SELECT COUNT(*) FROM symbol_embeddings WHERE provider='onnx'").fetchone()[0]
                if onnx_count:
                    self._log(f"  ONNX vectors for {_format_count(onnx_count)} symbols")
            except Exception:  # noqa: BLE001 — see optional-ONNX rationale below
                # Intentional silent guard: ONNX is optional — a missing
                # symbol_embeddings table or empty count is expected when the
                # ONNX backend was never installed. This is a cosmetic log
                # line; absence is the documented default, not a broken state.
                pass
            advice = _semantic_activation_advice(conn, self.root)
            if advice:
                self._log(f"  {advice}")
        except Exception as e:
            self._log(f"  Search index build failed (non-fatal): {e}")
            self._record_step("search_indexes", f"failed:{type(e).__name__}", error=str(e))

    def parse_issue_details(self, *, verbose: bool = False) -> dict:
        """Return this run's affected paths and the command for a full recheck."""
        if not self._parse_issue_paths:
            return {}
        files = sorted(
            path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else path.as_posix()
            for path in self._parse_issue_paths
        )
        shown = files if verbose else files[:5]
        return {"files": shown, "more": len(files) - len(shown), "detail_command": "roam index --force --verbose"}

    def _log_parse_issues(self, *, verbose: bool = False) -> None:
        details = self.parse_issue_details(verbose=verbose)
        if details:
            error_summary = get_parse_error_summary(Counter(self._parse_issue_paths.values()))
            self._log(f"  Parse issues in files processed in this run: {error_summary}")
            for path in details["files"]:
                self._log(f"    {path!r}")
            if details["more"]:
                self._log(f"    +{details['more']} more")
            if not verbose:
                self._log(f"    To check all files, run `{details['detail_command']}`.")

    def _record_manifest(self, conn, *, force: bool, include_excluded: bool, git_before: GitSnapshot) -> None:
        """Persist an index_manifest row capturing this run's environment.

        Best-effort: any failure logs (in verbose mode via ROAM_DEBUG) but
        never aborts indexing. The manifest is consumed by ``roam doctor``
        and bundle-import drift checks; missing it just means those
        consumers fall back to "no manifest".

        Per-step status is persisted into the dedicated
        ``index_manifest.steps_status`` column (W82/A8, migration seq
        52) so ``roam doctor`` can surface "your index is missing
        taint analysis because that step failed" rather than the
        generic stale-manifest signal. The ``cluster_signature`` cache
        key still rides along in ``notes`` (it's an indexer-internal
        gate, not a consumer signal).
        """
        step_status = getattr(self, "_step_status", None) or None
        cluster_sig = getattr(self, "_cluster_signature", None)
        phase_timings = self._phase_timer.timings if self._phase_timer else None
        # Execution options belong in explicit manifest metadata. Mixing them
        # into config_hash made `roam doctor` compare unlike values: the
        # indexer hashed force/include-excluded while the live-state probe
        # correctly hashes only .roam/config.json + .roamignore. That produced
        # a false config-drift warning immediately after every healthy index.
        notes_payload: dict = {
            "math_signals_version": MATH_SIGNALS_VERSION,
            "index_options": {
                "force": bool(force),
                "include_excluded": bool(include_excluded),
            },
        }
        if self._math_signals_retry:
            notes_payload["math_signals_retry"] = sorted(self._math_signals_retry)
        if self._js_package_scopes:
            # Missing directory keys represent no self-import entry. Keep ordinary
            # repositories without root self-exports from growing manifest history.
            notes_payload["js_package_scopes"] = {k: v for k, v in self._js_package_scopes.items() if v is not None}
        if cluster_sig:
            notes_payload["cluster_signature"] = cluster_sig
        if phase_timings:
            # W408: persist per-phase wallclock so ``roam doctor`` and
            # the W395-followup perf work can rank optimization candidates.
            notes_payload["phase_timings"] = phase_timings
        record_indexer_run(
            conn,
            self.root,
            profile="all",
            notes=notes_payload,
            steps_status=step_status,
            git_before=git_before,
        )

    def _set_completion_summary(self, conn, elapsed: float) -> None:
        file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        sym_count = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
        edge_count = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        self._log(
            f"Index complete: {_format_count(file_count)} files, "
            f"{_format_count(sym_count)} symbols, "
            f"{_format_count(edge_count)} edges ({elapsed:.1f}s)"
        )
        self._log("Index complete.")
        self.summary = {
            "files": file_count,
            "symbols": sym_count,
            "edges": edge_count,
            "elapsed": round(elapsed, 1),
            "up_to_date": False,
        }

    def _run_metric_phases(self, conn, force: bool, changed_paths=None) -> None:
        """Phases 3-7: graph metrics, git history, effects/taint, health/load,
        search indexes. The O(repo) metric layer — skipped by a light reindex."""
        self._phase_timer.begin_phase(3, "Computing graph metrics...")
        G, detect_clusters, label_clusters, store_clusters = self._compute_graph_metrics(conn, force=force)
        self._phase_timer.begin_phase(4, "Analyzing git history...")
        self._run_git_analysis(conn, force=force)
        self._run_clustering(conn, G, detect_clusters, label_clusters, store_clusters, force=force)
        self._phase_timer.begin_phase(5, "Computing effects & taint flow...")
        self._run_effect_analysis(conn, G, changed_paths=changed_paths)
        self._run_taint_analysis(conn, G)
        # W440: release the Phase 2 source/tree cache before Phase 6 so peak
        # memory drops back before health + cognitive load.
        self._phase5_cache.clear()
        self._phase_timer.begin_phase(6, "Computing health & cognitive load...")
        self._compute_health_and_load(conn, G)
        self._phase_timer.begin_phase(7, "Building search indexes...")
        self._build_search_indexes(conn, force=force)

    def _finalize_light_reindex(self, conn, files_to_process: list[str]) -> None:
        """Light reindex tail. Phases 1-2 already refreshed symbols + edges, so the
        graph STRUCTURE is correct; light skips the O(repo) metric phases the caller
        (e.g. `roam verify`) never reads — graph_metrics, git, effects/taint (~113s
        on roam-code), health/load, and the vector half of search.

        W1510 — the FTS5 rowid sync is NOT skippable. Phase 1 CASCADE-deletes an
        edited file's symbols and re-inserts them under fresh AUTOINCREMENT ids, so
        skipping the whole search phase left the new ids with no ``symbol_fts`` row
        (invisible to lexical search, because the search JOIN drops rows whose rowid
        has no symbol) while the old rowids lingered as orphans holding pre-edit
        text. That silently cost ~13 points of recall@20 on a long-lived index and
        row COUNTS could not detect it — an in-place edit keeps the count constant.
        The FTS-only diff is cheap (163 ms no-op / 774 ms repair on 45k symbols)
        against the ~113 s this path exists to skip, so light now pays it. The
        TF-IDF/ONNX vectors remain deferred and are recorded as skipped.

        The processed files now carry their REAL hash/mtime, so a later incremental
        `roam index` would see them as unchanged and never recompute the skipped
        metrics — leaving pagerank/effects/churn/health stale until --force. Poison
        the stored hash so the next full run re-detects them. Set mtime=0 too:
        `get_index_changed_files` takes an mtime fast-path and skips the hash check on an
        mtime match, so poisoning the hash alone would be short-circuited; mtime=0
        forces it past the fast-path into the (poisoned) hash comparison.
        """
        self._phase5_cache.clear()
        self._sync_light_fts(conn)
        if files_to_process:
            conn.executemany(
                "UPDATE files SET hash = 'roam-light-pending', mtime = 0 WHERE path = ?",
                [(p,) for p in files_to_process],
            )

    def _sync_light_fts(self, conn) -> None:
        """Keep lexical search correct across a light reindex (W1510).

        Records ``search_indexes`` as ``ok:fts_only`` (vectors deferred) or as a
        failure/skip, so ``roam doctor`` and any consumer reading the manifest can
        tell a light-refreshed index from a fully-built one instead of inferring
        health from silence.
        """
        t0 = time.perf_counter()
        try:
            from roam.search.index_embeddings import sync_fts_rowids

            result = sync_fts_rowids(conn)
        except Exception as exc:  # noqa: BLE001 — never fail a light reindex on search
            log_swallowed("index.indexer:light_fts_sync", exc)
            self._record_step(
                "search_indexes",
                f"failed:{type(exc).__name__}",
                error=str(exc),
                duration_ms=(time.perf_counter() - t0) * 1000.0,
            )
            return
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if not result["synced"]:
            self._record_step(
                "search_indexes",
                f"skipped:{result['reason']}",
                duration_ms=elapsed_ms,
            )
            return
        self._phase_timer.record_phase("search_indexes", elapsed_ms / 1000.0)
        self._record_step("search_indexes", "ok:fts_only", duration_ms=elapsed_ms)
        self._record_step("search_vectors", "skipped:light_reindex")

    def _do_run(self, force: bool, verbose: bool = False, include_excluded: bool = False, light: bool = False):
        t0 = time.monotonic()
        # W408: phase wall-clock map. Persisted into the manifest ``notes``
        # JSON under "phase_timings". Stable keys live in ``_PhaseTimer``.
        self._phase_timer = _PhaseTimer(self._quiet, self._log)
        self._math_signals_retry.clear()
        t_discover = time.perf_counter()
        git_before = capture_git_snapshot(self.root)
        self._log("Discovering files...")
        from roam.languages.js_package_entry import package_scope_snapshot

        all_files = discover_files(self.root, include_excluded=include_excluded)
        self._js_package_scopes = package_scope_snapshot(self.root, all_files)
        self._log(f"  {_format_count(len(all_files))} files found")

        saved_annotations = self._reset_index_for_force(force)

        with open_db(project_root=self.root, disclose_freshness=False, apply_query_timeout=False) as conn:
            if force:
                added = all_files
                modified = []
                removed = []
            else:
                added, modified, removed = get_index_changed_files(
                    conn, all_files, self.root, git_snapshot=git_before, package_scopes=self._js_package_scopes
                )
            # Discover-phase wallclock covers ls-files + change detection.
            self._phase_timer.record_phase("discover", time.perf_counter() - t_discover)

            total_changed = len(added) + len(modified) + len(removed)
            if total_changed == 0:
                # W985-incremental: surface the source-of-truth (mtime+hash via
                # ``get_index_changed_files``), the file count covered by the check,
                # AND the ``--force`` opt-out so an operator running ``roam
                # index`` / ``roam health`` and expecting fresh metrics can
                # disambiguate "nothing to do" from "broken / stale index"
                # without re-reading the files table. Same diagnosis-shadowing
                # shape as the W985 shallow-history filter and the W985-followup
                # HEAD-unchanged skip in git_stats.py: the existing "Index is
                # up to date." line was technically correct but did not name
                # WHY the skip happened nor the opt-out, so a reader who saw
                # zero progress had no way to know whether the mtime+hash check
                # had agreed or whether discovery had silently dropped files.
                file_count = len(all_files)
                self._log(
                    f"Index is up to date "
                    f"({_format_count(file_count)} files unchanged by mtime+hash) "
                    f"— pass --force to re-index anyway"
                )
                if not light:
                    # The working tree may have been indexed before its changes
                    # were committed. In that case a later commit advances HEAD
                    # without changing any file hashes, so the source fast path
                    # still has Git metadata to refresh. collect_git_stats keeps
                    # the unchanged-HEAD case cheap and re-runs only when the
                    # manifest/cache proof is incomplete.
                    self._phase_timer.begin_phase(4, "Checking git history...")
                    self._run_git_analysis(conn)
                    self._phase_timer.close_open_phase()
                    self._record_manifest(conn, force=force, include_excluded=include_excluded, git_before=git_before)
                self.summary = {
                    "files": 0,
                    "symbols": 0,
                    "edges": 0,
                    "elapsed": 0.0,
                    "up_to_date": True,
                }
                return

            self._log(f"  {len(added)} added, {len(modified)} modified, {len(removed)} removed")

            changed_paths = removed + modified
            changed_file_ids = _file_ids_for_paths(conn, changed_paths)
            affected_file_ids = set()
            if not force and changed_file_ids:
                # A pure rename (modified=[], removed=[old]) still needs neighbor
                # recovery: edges into old.qualified_name are CASCADE-deleted, and
                # the third-party callers must be re-extracted to point at the new
                # symbol id. Gating on `modified` truthiness skipped that path.
                affected_file_ids = self._find_affected_neighbor_files(conn, changed_file_ids)

            if not force and any(path.endswith(".py") for path in added + removed):
                # New or removed modules can change a previously missing or ambiguous
                # re-export. Such lookups have no complete prior dependency edge.
                affected_file_ids.update(
                    row[0]
                    for row in conn.execute(
                        "SELECT DISTINCT s.file_id FROM symbols s JOIN symbols p ON s.parent_id=p.id "
                        "JOIN files f ON f.id=s.file_id WHERE f.language='python' "
                        "AND s.kind IN ('class','protocol','typeddict','namedtuple','dataclass') "
                        "AND p.kind IN ('function','method','property','validator') AND s.signature LIKE '%(%'"
                    )
                )
                affected_file_ids.difference_update(changed_file_ids)

            _delete_changed_files(conn, changed_paths)

            get_extractor = _try_import_get_extractor()
            compute_complexity_fn = _try_import_complexity()

            # 3-6. Parse, extract, store
            files_to_process = added + modified
            self._phase_timer.begin_phase(1, f"Parsing & extracting symbols ({len(files_to_process)} files)...")
            all_symbol_rows, all_references, file_id_by_path = self._process_files(
                conn,
                files_to_process,
                get_extractor,
                compute_complexity_fn,
                verbose,
            )

            # Load existing symbols for incremental
            if not force:
                _merge_existing_symbols(conn, all_symbol_rows)

            _refresh_file_id_map(conn, file_id_by_path)

            # Fix incremental edge loss: re-extract only affected neighbors
            # instead of all unchanged files (O(affected) vs O(N)).
            #
            # Drop the historical `and modified` clause: a pure rename
            # (added=[new], removed=[old], modified=[]) still CASCADE-deletes
            # the old symbol rows, which removes edges into them. The neighbor
            # callers must be re-extracted to retarget the new symbol ids, or
            # `roam impact <renamed_symbol>` silently under-reports callers.
            # `affected_file_ids` already encodes "anything to re-extract";
            # `changed_file_ids` is its source and is non-empty for renames too.
            if not force and affected_file_ids:
                self._re_extract_affected(
                    conn,
                    affected_file_ids,
                    get_extractor,
                    all_references,
                    verbose,
                )

            self._phase_timer.begin_phase(2, "Resolving references...")
            self._resolve_and_store_edges(conn, all_references, all_symbol_rows, file_id_by_path)
            self._run_post_resolvers(conn)
            if not light:
                # Incremental effects: on a non-force reindex, only the files
                # re-parsed this run (added + modified) need re-classification;
                # unchanged files reuse their stored direct effects. --force
                # passes None to re-classify everything.
                effect_changed_paths = None if force else set(files_to_process)
                self._run_metric_phases(conn, force, changed_paths=effect_changed_paths)
            else:
                self._finalize_light_reindex(conn, files_to_process)
            self._restore_or_relink_annotations(conn, force, saved_annotations)
            # W408: close the last open phase before any post-phase bookkeeping.
            self._phase_timer.close_open_phase()
            self._log_parse_issues(verbose=verbose)
            self._set_completion_summary(conn, time.monotonic() - t0)
            self._record_manifest(conn, force=force, include_excluded=include_excluded, git_before=git_before)

        try:
            from roam.graph.builder import clear_graph_cache

            clear_graph_cache()
        except Exception as exc:
            # Loud-fallback per CLAUDE.md §"Make fallback chains loud" — if the
            # post-index cache invalidation fails, an in-process caller could
            # read a stale graph built against the pre-reindex symbol set.
            # Surface the lineage so a stale-graph bug has a discoverable cause.
            log_swallowed("index.indexer:clear_graph_cache", exc)
