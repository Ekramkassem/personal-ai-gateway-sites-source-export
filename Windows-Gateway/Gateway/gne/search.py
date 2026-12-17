"""Lazy ripgrep wrapper with standalone rg.exe resolver, background search IDs, and pagination/cancel.

Package import-light: no subprocesses, threads, or rg probes occur on import.
Never uses shell=True or imports gateway_v* / FastMCP.
"""

from __future__ import annotations

import atexit
import base64
import glob as _glob
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import fs as _fs
from . import job_object

DEFAULT_MAX_RESULTS = 1000
DEFAULT_MAX_CONTEXT_ENTRIES = 10000
DEFAULT_PAGE_LIMIT = 100
DEFAULT_WAIT_SECONDS = 2.0
MAX_RETAINED_SESSIONS = 64
MAX_ACTIVE_SESSIONS = 16
MAX_STDERR_BYTES = 16384


def _is_valid_rg_binary(candidate: str | os.PathLike[str] | None) -> bool:
    """Return True if `candidate` points to an existing non-empty executable file."""
    if not candidate:
        return False
    try:
        p = Path(candidate)
        return p.is_file() and p.stat().st_size > 0
    except OSError:
        return False


def _candidate_rg_patterns() -> list[str]:
    """Return ordered targeted glob patterns for standalone rg.exe discovery on Windows."""
    patterns: list[str] = []
    repo_root = Path(__file__).resolve().parent.parent.parent
    gateway_dir = Path(__file__).resolve().parent.parent

    # 1. Repo-local / toolkit locations
    patterns.extend(
        [
            str(gateway_dir / "bin" / "rg.exe"),
            str(repo_root / "bin" / "rg.exe"),
            str(repo_root / "tools" / "rg.exe"),
        ]
    )

    local_app = os.environ.get("LOCALAPPDATA", "")
    user_prof = os.environ.get("USERPROFILE", "")
    prog_files = os.environ.get("ProgramFiles", "")
    prog_files_x86 = os.environ.get("ProgramFiles(x86)", "")

    if local_app:
        patterns.extend(
            [
                os.path.join(local_app, "BRAIN-MCP", "toolkit", "rg.exe"),
                os.path.join(local_app, "BRAIN-MCP", "toolkit", "bin", "rg.exe"),
                os.path.join(local_app, "OpenAI", "Codex", "bin", "*", "rg.exe"),
                os.path.join(local_app, "Programs", "t3code", "resources", "node_modules", "*", "*", "bin", "rg.exe"),
                os.path.join(local_app, "Programs", "Microsoft VS Code", "resources", "app", "node_modules", "@vscode", "ripgrep", "bin", "rg.exe"),
                os.path.join(local_app, "Programs", "cursor", "resources", "app", "node_modules", "@vscode", "ripgrep", "bin", "rg.exe"),
                os.path.join(local_app, "Programs", "Antigravity", "resources", "app", "node_modules", "@vscode", "ripgrep", "bin", "rg.exe"),
                os.path.join(local_app, "Programs", "Windsurf", "resources", "app", "node_modules", "@vscode", "ripgrep", "bin", "rg.exe"),
                os.path.join(local_app, "Microsoft", "WinGet", "Packages", "BurntSushi.ripgrep*", "*", "rg.exe"),
            ]
        )

    if user_prof:
        patterns.extend(
            [
                os.path.join(user_prof, ".cache", "opencode", "bin", "ripgrep", "*", "rg.exe"),
                os.path.join(user_prof, ".codex", "packages", "standalone", "releases", "*", "codex-path", "rg.exe"),
                os.path.join(user_prof, ".codex", "packages", "app-server-daemon", "releases", "*", "codex-path", "rg.exe"),
                os.path.join(user_prof, "scoop", "shims", "rg.exe"),
                os.path.join(user_prof, "scoop", "apps", "ripgrep", "current", "rg.exe"),
                os.path.join(user_prof, ".cargo", "bin", "rg.exe"),
            ]
        )

    if prog_files:
        patterns.append(
            os.path.join(prog_files, "Microsoft VS Code", "resources", "app", "node_modules", "@vscode", "ripgrep", "bin", "rg.exe")
        )
    if prog_files_x86:
        patterns.append(
            os.path.join(prog_files_x86, "Microsoft VS Code", "resources", "app", "node_modules", "@vscode", "ripgrep", "bin", "rg.exe")
        )

    if os.name == "nt":
        patterns.append(r"C:\ProgramData\chocolatey\bin\rg.exe")

    return patterns


_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_RG_VERSION_RE = re.compile(r"\bripgrep\s+([0-9]+(?:\.[0-9]+)*(?:[-+][A-Za-z0-9._-]+)?)", re.IGNORECASE)


def _normalize_sha256_pin(expected_sha256: str | None) -> str | None:
    """Resolve and validate an optional SHA-256 pin from arg or GNE_RG_SHA256."""
    raw = expected_sha256 if expected_sha256 is not None else os.environ.get("GNE_RG_SHA256")
    if raw is None:
        return None
    pin = raw.strip().lower()
    if not pin:
        return None
    if not _SHA256_HEX_RE.fullmatch(pin):
        raise ValueError("Invalid SHA-256 pin; expected 64 hex characters")
    return pin


def _probe_rg_version(rg_path: str) -> tuple[str | None, str | None]:
    """Run `rg --version` with shell=False and return (version, first_line)."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [rg_path, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5.0,
            shell=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    if proc.returncode != 0:
        return None, None
    first_line = proc.stdout.decode("utf-8", errors="replace").splitlines()[0].strip() if proc.stdout else ""
    m = _RG_VERSION_RE.search(first_line)
    return (m.group(1) if m else None), (first_line or None)


def _iter_rg_candidates(explicit_path: str | os.PathLike[str] | None = None) -> list[tuple[str, str]]:
    """Return ordered (source_label, candidate_path) pairs without duplicates."""
    seen: set[str] = set()
    candidates: list[tuple[str, str]] = []

    def _add(source: str, path_val: str | os.PathLike[str] | None) -> None:
        if not path_val:
            return
        p_str = os.fspath(path_val)
        key = os.path.normcase(os.path.abspath(p_str))
        if key not in seen and _is_valid_rg_binary(p_str):
            seen.add(key)
            candidates.append((source, p_str))

    if explicit_path is not None:
        _add("explicit", explicit_path)
        return candidates

    for env_key in ("GNE_RG_PATH", "RIPGREP_PATH"):
        env_val = os.environ.get(env_key)
        if env_val:
            _add(f"env:{env_key}", env_val)

    which_hit = shutil.which("rg") or shutil.which("rg.exe")
    if which_hit:
        _add("PATH", which_hit)

    for pattern in _candidate_rg_patterns():
        if any(ch in pattern for ch in "*?["):
            for hit in sorted(_glob.glob(pattern), reverse=True):
                _add("standalone", hit)
        else:
            _add("standalone", pattern)

    return candidates


_RG_INFO_CACHE_LOCK = threading.Lock()
_RG_INFO_CACHE: dict[tuple[str, int, int], tuple[str, str | None, str | None]] = {}


def resolve_rg_info(
    explicit_path: str | os.PathLike[str] | None = None,
    *,
    expected_sha256: str | None = None,
    probe_version: bool = True,
) -> dict[str, Any]:
    """Resolve standalone ripgrep binary lazily with optional SHA-256 pin and version probe."""
    pin = _normalize_sha256_pin(expected_sha256)
    candidates = _iter_rg_candidates(explicit_path)

    if not candidates:
        return {
            "ok": False,
            "path": None,
            "sha256": None,
            "size": None,
            "version": None,
            "version_line": None,
            "pin_verified": False,
            "expected_sha256": pin,
            "source": None,
            "error": "ripgrep_not_found",
        }

    mismatches: list[dict[str, Any]] = []
    for source, cand_path in candidates:
        try:
            st = os.stat(cand_path)
            cache_key = (cand_path, st.st_mtime_ns, st.st_size)
            with _RG_INFO_CACHE_LOCK:
                cached = _RG_INFO_CACHE.get(cache_key)
            if cached is not None:
                digest, version, version_line = cached
            else:
                digest = _fs.file_sha256(cand_path).lower()
                version, version_line = (None, None)
                with _RG_INFO_CACHE_LOCK:
                    _RG_INFO_CACHE[cache_key] = (digest, version, version_line)
        except OSError:
            continue

        if pin is not None and digest != pin:
            mismatches.append({"path": cand_path, "sha256": digest, "source": source})
            continue

        if probe_version and version is None:
            version, version_line = _probe_rg_version(cand_path)
            with _RG_INFO_CACHE_LOCK:
                _RG_INFO_CACHE[cache_key] = (digest, version, version_line)
        return {
            "ok": True,
            "path": cand_path,
            "sha256": digest,
            "size": st.st_size,
            "version": version,
            "version_line": version_line,
            "pin_verified": pin is not None,
            "expected_sha256": pin,
            "source": source,
            "error": None,
        }

    return {
        "ok": False,
        "path": None,
        "sha256": None,
        "size": None,
        "version": None,
        "version_line": None,
        "pin_verified": False,
        "expected_sha256": pin,
        "source": None,
        "error": "ripgrep_sha256_mismatch",
        "mismatches": mismatches[:10],
    }


def resolve_rg_path(
    explicit_path: str | os.PathLike[str] | None = None,
    *,
    expected_sha256: str | None = None,
) -> str | None:
    """Resolve standalone ripgrep binary path lazily without assuming rg is on PATH."""
    info = resolve_rg_info(explicit_path, expected_sha256=expected_sha256, probe_version=False)
    return info["path"] if info.get("ok") else None


def _extract_rg_text(obj: dict[str, Any] | None) -> str:
    """Decode ripgrep JSON `text` or base64 `bytes` payloads cleanly."""
    if not obj:
        return ""
    if "text" in obj:
        return str(obj["text"])
    if "bytes" in obj:
        raw = base64.b64decode(obj["bytes"])
        return raw.decode("utf-8", errors="replace")
    return ""


def _normalize_globs(glob: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if glob is None:
        return []
    if isinstance(glob, str):
        parts = [g.strip() for g in glob.split(",") if g.strip()]
        return parts
    return [str(g).strip() for g in glob if str(g).strip()]


@dataclass
class SearchSession:
    search_id: str
    root: str
    query: str
    rg_path: str
    argv: list[str]
    max_results: int
    context_lines: int
    timeout_seconds: float | None = 60.0
    max_context_entries: int = DEFAULT_MAX_CONTEXT_ENTRIES
    status: str = "pending"  # pending, running, completed, stopped, error
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    truncated: bool = False
    contexts_truncated: bool = False
    error: str | None = None
    stats: dict[str, Any] | None = None
    matches: list[dict[str, Any]] = field(default_factory=list)
    contexts: list[dict[str, Any]] = field(default_factory=list)
    _stderr_chunks: list[bytes] = field(default_factory=list)
    _stderr_bytes: int = 0
    cond: threading.Condition = field(default_factory=threading.Condition)
    stop_event: threading.Event = field(default_factory=threading.Event)
    proc: subprocess.Popen[bytes] | None = None
    _job: job_object.JobObject | None = None
    job_assigned: bool = False
    _job_error: str | None = None
    _job_lock: threading.Lock = field(default_factory=threading.Lock)
    thread: threading.Thread | None = None
    stderr_thread: threading.Thread | None = None
    _timer: threading.Timer | None = None
    owner_agent: str | None = None
    run_id: str | None = None
    task_id: str | None = None

    def start(self) -> None:
        with self.cond:
            if self.status != "pending" or self.stop_event.is_set():
                return
            self.status = "running"
            self.started_at = time.monotonic()

            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            try:
                self.proc = subprocess.Popen(
                    self.argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    shell=False,
                    creationflags=creationflags,
                )
            except OSError as exc:
                self.status = "error"
                self.error = f"{type(exc).__name__}: {exc}"
                self.finished_at = time.monotonic()
                self.cond.notify_all()
                return

            if os.name == "nt":
                try:
                    job = job_object.JobObject(kill_on_job_close=True)
                    ok, err = job.assign_pid(self.proc.pid)
                    if ok:
                        with self._job_lock:
                            self._job = job
                            self.job_assigned = True
                    else:
                        self._job_error = f"assign_pid_failed:{err}"
                        job.close()
                except Exception as exc:
                    self._job_error = f"{type(exc).__name__}:{exc}"

            if self.stop_event.is_set():
                self._terminate_proc()
                self.status = "stopped"
                self.finished_at = time.monotonic()
                self.cond.notify_all()
                return

            if self.timeout_seconds is not None and self.timeout_seconds >= 0:
                timer = threading.Timer(self.timeout_seconds, self._on_timeout)
                timer.daemon = True
                timer.name = f"gne-rg-to-{self.search_id[:8]}"
                self._timer = timer
                timer.start()

            self.stderr_thread = threading.Thread(
                target=self._stderr_drain_loop,
                name=f"gne-rg-err-{self.search_id[:8]}",
                daemon=True,
            )
            self.stderr_thread.start()

            self.thread = threading.Thread(
                target=self._reader_loop,
                name=f"gne-rg-{self.search_id[:8]}",
                daemon=True,
            )
            self.thread.start()

    def _on_timeout(self) -> None:
        with self.cond:
            if self.status != "running":
                return
            self.error = "search_timeout"
            self.truncated = True
        self.stop_event.set()
        self._terminate_proc()

    def _stderr_drain_loop(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        stderr = proc.stderr
        try:
            while True:
                chunk = stderr.read(4096)
                if not chunk:
                    break
                with self.cond:
                    if self._stderr_bytes < MAX_STDERR_BYTES:
                        take = chunk[: MAX_STDERR_BYTES - self._stderr_bytes]
                        self._stderr_chunks.append(take)
                        self._stderr_bytes += len(take)
        except OSError:
            pass
        finally:
            try:
                stderr.close()
            except OSError:
                pass

    def _detach_job(self) -> job_object.JobObject | None:
        with self._job_lock:
            job = self._job
            self._job = None
            return job

    def _terminate_proc(self) -> None:
        job = self._detach_job()
        if job is not None:
            try:
                job.terminate(exit_code=1)
            except Exception:
                pass
            try:
                job.close()
            except Exception:
                pass
        with self._job_lock:
            proc = self.proc
            if proc is None or proc.poll() is not None:
                return
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=0.5)
            except OSError:
                pass

    def _reader_loop(self) -> None:
        proc = self.proc
        assert proc is not None
        stdout = proc.stdout
        try:
            if stdout is not None:
                for raw_line in iter(stdout.readline, b""):
                    if self.stop_event.is_set():
                        break
                    if self.timeout_seconds is not None and self.started_at is not None:
                        if time.monotonic() - self.started_at > self.timeout_seconds:
                            self._on_timeout()
                            break

                    line_str = raw_line.decode("utf-8", errors="replace").strip()
                    if not line_str:
                        continue
                    try:
                        event = json.loads(line_str)
                    except ValueError:
                        continue

                    etype = event.get("type")
                    data = event.get("data") or {}
                    if etype == "match":
                        submatches = [
                            {
                                "text": _extract_rg_text(sm.get("match")),
                                "start": sm.get("start"),
                                "end": sm.get("end"),
                            }
                            for sm in data.get("submatches", [])
                        ]
                        col = (submatches[0]["start"] + 1) if submatches and isinstance(submatches[0].get("start"), int) else 1
                        item = {
                            "path": _fs.display_path(_extract_rg_text(data.get("path"))),
                            "line_number": data.get("line_number"),
                            "column": col,
                            "absolute_offset": data.get("absolute_offset"),
                            "line": _extract_rg_text(data.get("lines")).rstrip("\r\n"),
                            "submatches": submatches,
                        }
                        hit_cap = False
                        with self.cond:
                            if len(self.matches) < self.max_results:
                                self.matches.append(item)
                                self.cond.notify_all()
                            if len(self.matches) >= self.max_results:
                                self.truncated = True
                                hit_cap = True
                        if hit_cap:
                            self._terminate_proc()
                            break
                    elif etype == "context" and self.context_lines > 0:
                        ctx = {
                            "path": _fs.display_path(_extract_rg_text(data.get("path"))),
                            "line_number": data.get("line_number"),
                            "line": _extract_rg_text(data.get("lines")).rstrip("\r\n"),
                        }
                        with self.cond:
                            if len(self.contexts) < self.max_context_entries:
                                self.contexts.append(ctx)
                            else:
                                self.contexts_truncated = True
                    elif etype == "summary":
                        with self.cond:
                            self.stats = data.get("stats")
        finally:
            if self._timer is not None:
                self._timer.cancel()
            if stdout is not None:
                try:
                    stdout.close()
                except OSError:
                    pass
            if self.stderr_thread is not None and self.stderr_thread.is_alive():
                self.stderr_thread.join(timeout=1.0)
            rc = proc.poll()
            if rc is None:
                try:
                    rc = proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self._terminate_proc()
                    rc = proc.poll()
            job = self._detach_job()
            if job is not None:
                try:
                    job.close()
                except Exception:
                    pass
                    rc = proc.poll()

            with self.cond:
                stderr_data = b"".join(self._stderr_chunks)
                if self.stop_event.is_set() and self.error is None:
                    self.status = "stopped"
                elif self.error is not None:
                    self.status = "error"
                elif rc not in (0, 1, None) and not self.truncated:
                    # ripgrep exit codes: 0 = matches found, 1 = no matches, 2 = error
                    msg = stderr_data.decode("utf-8", errors="replace").strip()
                    self.status = "error"
                    self.error = msg or f"rg exited with code {rc}"
                else:
                    self.status = "completed"
                self.finished_at = time.monotonic()
                self.cond.notify_all()

    def read_page(
        self,
        offset: int,
        limit: int,
        *,
        wait_seconds: float = DEFAULT_WAIT_SECONDS,
        include_context: bool = True,
    ) -> dict[str, Any]:
        if self.status == "pending":
            self.start()

        target_count = offset + limit
        deadline = time.monotonic() + max(0.0, float(wait_seconds))

        with self.cond:
            while self.status == "running" and len(self.matches) < target_count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(timeout=min(remaining, 0.2))

            total = len(self.matches)
            page = list(self.matches[offset : offset + limit])
            status = self.status
            done = status != "running"
            has_more = (offset + len(page) < total) or (not done)

            page_context: list[dict[str, Any]] = []
            if include_context and self.context_lines > 0 and page:
                ranges_by_file: dict[str, list[tuple[int, int]]] = {}
                for m in page:
                    ln = m.get("line_number")
                    if isinstance(ln, int):
                        ranges_by_file.setdefault(m["path"], []).append(
                            (ln - self.context_lines, ln + self.context_lines)
                        )
                for ctx in self.contexts:
                    ln = ctx.get("line_number")
                    ranges = ranges_by_file.get(ctx["path"])
                    if ranges and isinstance(ln, int):
                        if any(lo <= ln <= hi for lo, hi in ranges):
                            page_context.append(ctx)

            return {
                "ok": status != "error" or bool(page),
                "search_id": self.search_id,
                "status": status,
                "done": done,
                "offset": offset,
                "limit": limit,
                "count": len(page),
                "total_loaded": total,
                "has_more": has_more,
                "next_offset": offset + len(page),
                "truncated": self.truncated,
                "contexts_truncated": self.contexts_truncated,
                "results": page,
                "context": page_context,
                "stats": self.stats,
                "error": self.error,
            }

    def stop(self) -> dict[str, Any]:
        self.stop_event.set()
        if self._timer is not None:
            self._timer.cancel()
        with self.cond:
            was_pending = self.status == "pending"
            if was_pending:
                self.status = "stopped"
                self.finished_at = time.monotonic()
                self.cond.notify_all()
        if not was_pending:
            self._terminate_proc()
            thread = self.thread
            if thread is not None and thread.is_alive():
                thread.join(timeout=1.0)
            stderr_thread = self.stderr_thread
            if stderr_thread is not None and stderr_thread.is_alive():
                stderr_thread.join(timeout=1.0)
            with self.cond:
                if self.status == "running":
                    self.status = "stopped"
                self.cond.notify_all()
        with self.cond:
            return {
                "ok": True,
                "search_id": self.search_id,
                "stopped": True,
                "status": self.status,
                "total_loaded": len(self.matches),
            }


class _SearchManager:
    """Lazy in-memory registry of active and recent search sessions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, SearchSession] = {}
        self._cached_rg_info: dict[str, Any] | None = None
        self._cached_rg_key: tuple[str | None, str | None] | None = None
        self._atexit_registered = False

    def _ensure_atexit_locked(self) -> None:
        if not self._atexit_registered:
            atexit.register(shutdown_all_searches)
            self._atexit_registered = True

    def get_rg_info(
        self,
        explicit_path: str | os.PathLike[str] | None = None,
        *,
        expected_sha256: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        pin = _normalize_sha256_pin(expected_sha256)
        exp_key = os.fspath(explicit_path) if explicit_path is not None else None
        cache_key = (exp_key, pin)

        with self._lock:
            if (
                not force_refresh
                and self._cached_rg_info is not None
                and self._cached_rg_key == cache_key
                and self._cached_rg_info.get("ok")
                and _is_valid_rg_binary(self._cached_rg_info.get("path"))
            ):
                return dict(self._cached_rg_info)

        info = resolve_rg_info(explicit_path, expected_sha256=pin, probe_version=True)
        if info.get("ok"):
            with self._lock:
                self._cached_rg_info = dict(info)
                self._cached_rg_key = cache_key
        return info

    def get_rg(
        self,
        explicit_path: str | os.PathLike[str] | None = None,
        *,
        expected_sha256: str | None = None,
        force_refresh: bool = False,
    ) -> str | None:
        info = self.get_rg_info(explicit_path, expected_sha256=expected_sha256, force_refresh=force_refresh)
        return info["path"] if info.get("ok") else None

    def register(self, session: SearchSession) -> tuple[bool, int]:
        with self._lock:
            self._ensure_atexit_locked()
            active_count = sum(
                1 for s in self._sessions.values() if s.status in ("running", "pending")
            )
            if active_count >= MAX_ACTIVE_SESSIONS:
                return False, active_count
            self._sessions[session.search_id] = session
            if len(self._sessions) > MAX_RETAINED_SESSIONS:
                # Evict oldest finished sessions first
                finished = sorted(
                    (s for s in self._sessions.values() if s.status not in ("running", "pending") and s.search_id != session.search_id),
                    key=lambda s: s.created_at,
                )
                for old in finished[: len(self._sessions) - MAX_RETAINED_SESSIONS]:
                    self._sessions.pop(old.search_id, None)
            return True, active_count + 1

    def list_sessions(self) -> list[SearchSession]:
        with self._lock:
            return list(self._sessions.values())

    def get(self, search_id: str) -> SearchSession | None:
        with self._lock:
            return self._sessions.get(search_id)


_MANAGER_LOCK = threading.Lock()
_MANAGER: _SearchManager | None = None


def _get_manager(*, create: bool = True) -> _SearchManager | None:
    """Lazily create the in-memory search session manager on first search call."""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None and create:
            _MANAGER = _SearchManager()
        return _MANAGER


def stop_searches_for_task(
    task_id: str | None = None,
    *,
    run_id: str | None = None,
    owner_agent: str | None = None,
) -> dict[str, Any]:
    """Stop all search sessions matching the given provenance filters."""
    if task_id is None and run_id is None and owner_agent is None:
        raise ValueError("At least one of task_id, run_id, or owner_agent must be provided")
    mgr = _get_manager()
    with mgr._lock:
        targets = [
            s for s in mgr._sessions.values()
            if (task_id is None or s.task_id == task_id)
            and (run_id is None or s.run_id == run_id)
            and (owner_agent is None or s.owner_agent == owner_agent)
        ]
    stopped_ids = [s.stop()["search_id"] for s in targets]
    return {"ok": True, "stopped_count": len(stopped_ids), "search_ids": stopped_ids}


def shutdown_all_searches() -> dict[str, Any]:
    """Stop all active/pending background search sessions (registered lazily via atexit)."""
    mgr = _get_manager(create=False)
    if mgr is None:
        return {"ok": True, "stopped_count": 0}
    stopped = 0
    for sess in mgr.list_sessions():
        if sess.status in ("running", "pending"):
            try:
                sess.stop()
                stopped += 1
            except Exception:
                pass
    return {"ok": True, "stopped_count": stopped}


def _validate_finite_number(
    value: float | None,
    name: str,
    *,
    min_value: float = 0.0,
    max_value: float | None = None,
    allow_none: bool = False,
) -> float | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{name} must be a finite number >= {min_value}")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number")
    val = float(value)
    if not math.isfinite(val) or val < min_value:
        raise ValueError(f"{name} must be finite and >= {min_value}")
    if max_value is not None and val > max_value:
        raise ValueError(f"{name} must be <= {max_value}")
    return val


def search_start(
    root: str | os.PathLike[str],
    query: str,
    glob: str | list[str] | tuple[str, ...] | None = None,
    max_results: int = DEFAULT_MAX_RESULTS,
    context_lines: int = 0,
    *,
    case_sensitive: bool | None = None,
    regex: bool = True,
    hidden: bool = False,
    no_ignore: bool = False,
    rg_path: str | os.PathLike[str] | None = None,
    expected_rg_sha256: str | None = None,
    timeout_seconds: float | None = 60.0,
    defer: bool = False,
    owner_agent: str | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Start a background ripgrep search and return a search_id immediately.

    `timeout_seconds` enforces a wall-clock maximum duration from process start
    (default 60s), terminating ripgrep even during zero-match scans.
    """
    if not isinstance(query, str) or not query:
        raise ValueError("query must be a non-empty string")
    if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results < 1:
        raise ValueError("max_results must be an integer >= 1")
    if isinstance(context_lines, bool) or not isinstance(context_lines, int) or context_lines < 0:
        raise ValueError("context_lines must be an integer >= 0")
    timeout_seconds = _validate_finite_number(
        timeout_seconds, "timeout_seconds", min_value=0.0, max_value=3600.0, allow_none=True
    )

    root_norm = _fs.normalize_path(root)
    if not os.path.exists(_fs._os_path(root_norm)):
        return {
            "ok": False,
            "error": "root_not_found",
            "root": root_norm,
            "message": f"Search root does not exist: {root_norm}",
        }

    mgr = _get_manager()
    rg_info = mgr.get_rg_info(rg_path, expected_sha256=expected_rg_sha256)
    resolved_rg = rg_info.get("path")
    if not rg_info.get("ok") or not resolved_rg:
        err = rg_info.get("error", "ripgrep_not_found")
        msg = (
            "Resolved rg.exe failed expected SHA-256 pin verification."
            if err == "ripgrep_sha256_mismatch"
            else "Standalone rg.exe could not be resolved; set GNE_RG_PATH or install ripgrep."
        )
        return {
            "ok": False,
            "error": err,
            "root": root_norm,
            "expected_sha256": rg_info.get("expected_sha256"),
            "message": msg,
        }

    argv = [
        resolved_rg,
        "--json",
        "--line-number",
        "--column",
        "--with-filename",
    ]
    if context_lines > 0:
        argv.extend(["--context", str(context_lines)])
    if not regex:
        argv.append("--fixed-strings")
    if case_sensitive is True:
        argv.append("--case-sensitive")
    elif case_sensitive is False:
        argv.append("--ignore-case")
    else:
        argv.append("--smart-case")
    if hidden:
        argv.append("--hidden")
    if no_ignore:
        argv.append("--no-ignore")

    globs = _normalize_globs(glob)
    for g in globs:
        argv.extend(["--glob", g])

    argv.extend(["--", query, _fs._os_path(root_norm)])

    search_id = uuid.uuid4().hex
    max_ctx = min(DEFAULT_MAX_CONTEXT_ENTRIES, max(100, max_results * max(1, context_lines) * 2))
    session = SearchSession(
        search_id=search_id,
        root=root_norm,
        query=query,
        rg_path=resolved_rg,
        argv=argv,
        max_results=max_results,
        context_lines=context_lines,
        timeout_seconds=timeout_seconds,
        max_context_entries=max_ctx,
        owner_agent=owner_agent,
        run_id=run_id,
        task_id=task_id,
    )
    registered, active_count = mgr.register(session)
    if not registered:
        return {
            "ok": False,
            "error": "too_many_active_searches",
            "active_sessions": active_count,
            "max_active_searches": MAX_ACTIVE_SESSIONS,
            "message": f"Active search session cap ({MAX_ACTIVE_SESSIONS}) reached; stop an existing search first.",
        }

    if not defer:
        session.start()

    return {
        "ok": session.status != "error",
        "search_id": search_id,
        "status": session.status,
        "root": root_norm,
        "query": query,
        "globs": globs,
        "max_results": max_results,
        "context_lines": context_lines,
        "rg_path": resolved_rg,
        "rg_version": rg_info.get("version"),
        "rg_sha256": rg_info.get("sha256"),
        "rg_size": rg_info.get("size"),
        "rg_pin_verified": rg_info.get("pin_verified", False),
        "deferred": defer,
        "error": session.error,
    }


def search_read(
    search_id: str,
    offset: int = 0,
    limit: int = DEFAULT_PAGE_LIMIT,
    *,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    include_context: bool = True,
) -> dict[str, Any]:
    """Read a paginated slice of results for `search_id` (triggering execution if deferred)."""
    if not isinstance(search_id, str) or not search_id:
        raise ValueError("search_id must be a non-empty string")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be an integer >= 0")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be an integer >= 1")
    wait_val = _validate_finite_number(
        wait_seconds, "wait_seconds", min_value=0.0, max_value=300.0, allow_none=False
    )
    assert wait_val is not None

    session = _get_manager().get(search_id)
    if session is None:
        return {
            "ok": False,
            "search_id": search_id,
            "error": "search_not_found",
            "results": [],
        }
    return session.read_page(
        offset,
        limit,
        wait_seconds=wait_seconds,
        include_context=include_context,
    )


def search_stop(search_id: str) -> dict[str, Any]:
    """Cancel and clean up a running or deferred search session."""
    if not isinstance(search_id, str) or not search_id:
        raise ValueError("search_id must be a non-empty string")
    session = _get_manager().get(search_id)
    if session is None:
        return {
            "ok": False,
            "search_id": search_id,
            "stopped": False,
            "error": "search_not_found",
        }
    return session.stop()
