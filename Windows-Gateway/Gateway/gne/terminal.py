"""Dual-mode (pipe default + ConPTY opt-in) session lifecycle manager for GNE.

Public integration contract:
- start_process(executable, argv=(), cwd=None, mode="pipe", timeout_seconds=None)
  Note: `timeout_seconds` is an opt-in *inactivity* timeout (seconds of no child output
  and no `interact_with_process` input). Default is `None` so quiet long-running
  builds/tests are never killed for silence; `wait_initial_ms` (250 ms) bounds the
  short initial MCP response wait. Passive `read_process_output` polling does not
  reset `timeout_seconds`.
- interact_with_process(session_id, input_text)
- read_process_output(session_id, cursor=0, max_bytes=65536, *, stream="combined", stdout_cursor=None, stderr_cursor=None)
- list_sessions()
- terminate_session(session_id)

Pipe mode preserves distinct stdout and stderr pipes alongside a combined chronological view;
ConPTY mode ("pty") provides a merged pseudo-terminal stream.
Zero import side effects: session state is lazily initialized on first use.
Never imports gateway_v* or workflow. No shell=True, no privilege gates, no path jails.
"""

from __future__ import annotations

import atexit
from datetime import datetime, timezone
import math
import os
import threading
import time
from typing import Any, Mapping, Sequence
import uuid

if __package__:
    from . import conpty, job_object, runtime
else:
    import conpty  # type: ignore[no-redef]
    import job_object  # type: ignore[no-redef]
    import runtime  # type: ignore[no-redef]

MAX_SESSIONS = 64
_VALID_MODES = frozenset({"pipe", "pty"})
_VALID_STREAMS = frozenset({"combined", "stdout", "stderr"})


class TerminalSession:
    """In-memory session binding a Win32 pipe/ConPTY process, JobObject, and byte ring(s)."""

    def __init__(
        self,
        *,
        session_id: str,
        executable: str,
        argv: list[str],
        cwd: str | None,
        mode: str,
        timeout_seconds: float | None,
        ring_buffer_bytes: int,
        ps_bootstrapped: bool,
        py_utf8_applied: bool,
        job_meta: dict[str, Any],
        owner_agent: str | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
    ) -> None:
        if isinstance(ring_buffer_bytes, bool) or not isinstance(ring_buffer_bytes, int):
            raise TypeError("ring_buffer_bytes must be an int")
        if (
            ring_buffer_bytes < runtime.MIN_RING_BYTES
            or ring_buffer_bytes > runtime.MAX_RING_BYTES
        ):
            raise ValueError(
                f"ring_buffer_bytes must be between {runtime.MIN_RING_BYTES} and {runtime.MAX_RING_BYTES}"
            )

        self.session_id = session_id
        self.executable = executable
        self.argv = argv
        self.cwd = cwd
        self.mode = mode
        self.separate_stderr = mode == "pipe"
        self.timeout_seconds = timeout_seconds
        self.owner_agent = owner_agent
        self.run_id = run_id
        self.task_id = task_id

        if self.separate_stderr:
            if ring_buffer_bytes < 3 * runtime.MIN_RING_BYTES:
                c_cap = s_cap = e_cap = runtime.MIN_RING_BYTES
            else:
                c_cap = max(runtime.MIN_RING_BYTES, ring_buffer_bytes // 2)
                s_cap = max(runtime.MIN_RING_BYTES, (ring_buffer_bytes * 3) // 8)
                e_cap = max(runtime.MIN_RING_BYTES, ring_buffer_bytes - c_cap - s_cap)
            self.combined_ring = runtime.BoundedByteRing(c_cap)
            self.stdout_ring = runtime.BoundedByteRing(s_cap)
            self.stderr_ring: runtime.BoundedByteRing | None = runtime.BoundedByteRing(e_cap)
            self.ring_capacity_bytes = c_cap + s_cap + e_cap
        else:
            self.combined_ring = runtime.BoundedByteRing(ring_buffer_bytes)
            self.stdout_ring = self.combined_ring
            self.stderr_ring = None
            self.ring_capacity_bytes = ring_buffer_bytes

        # Legacy alias pointing to the combined view.
        self.ring = self.combined_ring

        self.powershell_utf8_bootstrapped = ps_bootstrapped
        self.python_utf8_defaults_applied = py_utf8_applied
        self.job_meta = job_meta
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.created_monotonic = time.monotonic()
        self.last_activity_at = self.created_monotonic

        self._lock = threading.Lock()
        self._stream_lock = threading.Lock()
        self._io_event = threading.Event()
        self._stdout_eof_seen = False
        self._stderr_eof_seen = not self.separate_stderr
        self._status = "starting"
        self._exit_code: int | None = None
        self._stop_event = threading.Event()
        self._backend: conpty.ConPtyProcess | conpty.Win32PipeProcess | None = None
        self._monitor_thread: threading.Thread | None = None
        self._cleanup_report: dict[str, Any] | None = None

    def attach_backend(
        self,
        backend: conpty.ConPtyProcess | conpty.Win32PipeProcess,
    ) -> None:
        with self._lock:
            self._backend = backend
            self._status = "running"
            self.last_activity_at = time.monotonic()
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop,
                name=f"gne-session-mon-{self.session_id[:8]}",
                daemon=True,
            )
            self._monitor_thread.start()

    def _on_output(self, chunk: bytes) -> None:
        with self._stream_lock:
            if self.separate_stderr:
                self.stdout_ring.append(chunk)
            self.combined_ring.append(chunk)
        with self._lock:
            self.last_activity_at = time.monotonic()
        self._io_event.set()

    def _on_stderr(self, chunk: bytes) -> None:
        with self._stream_lock:
            if self.stderr_ring is not None:
                self.stderr_ring.append(chunk)
            self.combined_ring.append(chunk)
        with self._lock:
            self.last_activity_at = time.monotonic()
        self._io_event.set()

    def _on_eof(self) -> None:
        with self._stream_lock:
            self._stdout_eof_seen = True
            if self.separate_stderr:
                self.stdout_ring.mark_eof()
                if self._stderr_eof_seen:
                    self.combined_ring.mark_eof()
            else:
                self.combined_ring.mark_eof()
        self._io_event.set()

    def _on_stderr_eof(self) -> None:
        with self._stream_lock:
            self._stderr_eof_seen = True
            if self.stderr_ring is not None:
                self.stderr_ring.mark_eof()
            if self._stdout_eof_seen:
                self.combined_ring.mark_eof()
        self._io_event.set()

    def _all_eof(self) -> bool:
        return self.combined_ring.eof and (
            self.stderr_ring is None or self.stderr_ring.eof
        )

    def detect_prompt(self) -> dict[str, Any]:
        info = runtime.detect_repl_prompt(self.combined_ring.tail_text())
        if info["detected"]:
            return info
        if self.separate_stderr:
            s_info = runtime.detect_repl_prompt(self.stdout_ring.tail_text())
            if s_info["detected"]:
                return s_info
            if self.stderr_ring is not None:
                e_info = runtime.detect_repl_prompt(self.stderr_ring.tail_text())
                if e_info["detected"]:
                    return e_info
        return info

    def touch(self) -> None:
        with self._lock:
            self.last_activity_at = time.monotonic()

    @property
    def pid(self) -> int:
        b = self._backend
        return b.pid if b is not None else 0

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def exit_code(self) -> int | None:
        with self._lock:
            return self._exit_code

    @property
    def job_assigned(self) -> bool:
        b = self._backend
        return b.job_assigned if b is not None else False

    def _monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                backend = self._backend
                timeout = self.timeout_seconds
                idle = time.monotonic() - self.last_activity_at
                status = self._status
            if backend is None or status != "running":
                break

            code = backend.wait_exit(0.2)
            if code is not None:
                # Drain and close backend completely BEFORE publishing exited status/exit_code.
                cleanup = backend.close(terminate=False)
                with self._lock:
                    if backend._exit_code is not None:
                        self._exit_code = backend._exit_code
                    elif self._exit_code is None:
                        self._exit_code = code
                    self._cleanup_report = cleanup
                    if self._status == "running":
                        self._status = "exited"
                self._io_event.set()
                break

            if timeout is not None and idle >= timeout:
                cleanup = backend.close(terminate=True, grace_seconds=0.5)
                with self._lock:
                    if backend._exit_code is not None:
                        self._exit_code = backend._exit_code
                    self._cleanup_report = cleanup
                    if self._status == "running":
                        self._status = "timed_out"
                self._io_event.set()
                break

    def wait_until_settled(
        self,
        *,
        start_combined: int,
        wait_ms: int,
        require_newline_for_prompt: bool,
        max_bytes: int,
    ) -> None:
        if wait_ms <= 0:
            return
        deadline = time.monotonic() + (wait_ms / 1000.0)

        while True:
            self._io_event.clear()
            with self._lock:
                status = self._status
            if status != "running" and self._all_eof():
                break

            if self.combined_ring.total_bytes > start_combined:
                delta_snap = self.combined_ring.read_text(start_combined, max_bytes)
                delta_text = delta_snap["text"]
                prompt_info = runtime.detect_repl_prompt(delta_text)
                if prompt_info["detected"]:
                    if not require_newline_for_prompt or (
                        "\n" in delta_text or "\r" in delta_text
                    ):
                        break

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._io_event.wait(timeout=min(0.05, remaining))

    def terminate(self, *, grace_seconds: float = 0.5) -> dict[str, Any]:
        self._stop_event.set()
        with self._lock:
            backend = self._backend
            prev_status = self._status
            monitor = self._monitor_thread

        already_stopped = prev_status in {"exited", "timed_out", "terminated"}
        cleanup: dict[str, Any]
        if backend is not None:
            cleanup = backend.close(
                terminate=not already_stopped, grace_seconds=grace_seconds
            )
        else:
            cleanup = {
                "ok": True,
                "method": "not_started",
                "terminated": False,
                "remaining_processes": 0,
                "job_closed": True,
            }

        with self._lock:
            if backend is not None and backend._exit_code is not None and self._exit_code is None:
                self._exit_code = backend._exit_code
            if self._status in {"running", "starting"}:
                self._status = "terminated"
            self._cleanup_report = cleanup
            status = self._status
            exit_code = self._exit_code

        self._io_event.set()
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(timeout=1.5)

        return {
            "ok": True,
            "session_id": self.session_id,
            "pid": self.pid,
            "status": status,
            "exit_code": exit_code,
            "already_stopped": already_stopped,
            "cleanup": cleanup,
        }

    def summary(self) -> dict[str, Any]:
        combined_stats = self.combined_ring.stats()
        stdout_stats = self.stdout_ring.stats()
        stderr_stats = (
            self.stderr_ring.stats()
            if self.stderr_ring is not None
            else {"total_bytes": 0, "buffered_bytes": 0, "eof": combined_stats["eof"]}
        )
        with self._lock:
            status = self._status
            exit_code = self._exit_code
            idle_seconds = round(max(0.0, time.monotonic() - self.last_activity_at), 3)
        return {
            "session_id": self.session_id,
            "pid": self.pid,
            "mode": self.mode,
            "owner_agent": self.owner_agent,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "separate_stderr": self.separate_stderr,
            "executable": self.executable,
            "argv": list(self.argv),
            "cwd": self.cwd,
            "status": status,
            "exit_code": exit_code,
            "total_bytes": combined_stats["total_bytes"],
            "buffered_bytes": combined_stats["buffered_bytes"],
            "combined_total_bytes": combined_stats["total_bytes"],
            "combined_buffered_bytes": combined_stats["buffered_bytes"],
            "stdout_total_bytes": stdout_stats["total_bytes"],
            "stdout_buffered_bytes": stdout_stats["buffered_bytes"],
            "stderr_total_bytes": stderr_stats["total_bytes"],
            "stderr_buffered_bytes": stderr_stats["buffered_bytes"],
            "eof": combined_stats["eof"],
            "job_assigned": self.job_assigned,
            "kill_on_job_close": bool(self.job_meta.get("kill_on_job_close", False)),
            "timeout_seconds": self.timeout_seconds,
            "idle_seconds": idle_seconds,
            "created_at": self.created_at,
        }


class SessionManager:
    """In-memory lazy registry of terminal sessions."""

    def __init__(self, max_sessions: int = MAX_SESSIONS) -> None:
        self.max_sessions = max_sessions
        self._lock = threading.Lock()
        self._sessions: dict[str, TerminalSession] = {}
        self._atexit_registered = False

    def _ensure_atexit_locked(self) -> None:
        if not self._atexit_registered:
            atexit.register(shutdown_all_sessions)
            self._atexit_registered = True

    def register(self, session: TerminalSession) -> None:
        with self._lock:
            self._ensure_atexit_locked()
            if len(self._sessions) >= self.max_sessions:
                evict_id = next(
                    (sid for sid, s in self._sessions.items() if s.status != "running"),
                    None,
                )
                if evict_id is None:
                    raise RuntimeError(
                        f"Maximum active terminal sessions ({self.max_sessions}) reached"
                    )
                self._sessions.pop(evict_id, None)
            self._sessions[session.session_id] = session

    def get(self, session_id: str) -> TerminalSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def remove(self, session_id: str) -> TerminalSession | None:
        with self._lock:
            return self._sessions.pop(session_id, None)

    def list_all(self) -> list[TerminalSession]:
        with self._lock:
            return list(self._sessions.values())


_manager_lock = threading.Lock()
_manager: SessionManager | None = None


def _get_manager(*, create: bool = True) -> SessionManager | None:
    global _manager
    with _manager_lock:
        if _manager is None and create:
            _manager = SessionManager()
        return _manager


def _validate_timeout(timeout_seconds: float | None) -> float | None:
    if timeout_seconds is None:
        return None
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        raise TypeError("timeout_seconds must be a finite number >= 0 or None")
    val = float(timeout_seconds)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError("timeout_seconds must be finite and >= 0")
    return val


def _validate_cursor(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _validate_max_bytes(max_bytes: int) -> int:
    if (
        isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or max_bytes < 1
        or max_bytes > runtime.MAX_RING_BYTES
    ):
        raise ValueError(f"max_bytes must be between 1 and {runtime.MAX_RING_BYTES}")
    return max_bytes


def start_process(
    executable: str | os.PathLike[str],
    argv: Sequence[str | os.PathLike[str]] = (),
    cwd: str | os.PathLike[str] | None = None,
    mode: str = "pipe",
    timeout_seconds: float | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cols: int = 120,
    rows: int = 30,
    ring_buffer_bytes: int = runtime.DEFAULT_RING_BYTES,
    bootstrap_powershell_utf8: bool = True,
    wait_initial_ms: int = 250,
    use_job_object: bool = True,
    owner_agent: str | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Start a process in pipe (default, separate stdout/stderr) or ConPTY ('pty') mode.

    `timeout_seconds` is an optional inactivity timeout (seconds without child output
    or interact_with_process input); default None leaves background builds running.
    `wait_initial_ms` bounds the short initial wait before returning the first snapshot.
    """
    if mode not in _VALID_MODES:
        raise ValueError(f"mode must be one of {sorted(_VALID_MODES)}, got {mode!r}")
    timeout = _validate_timeout(timeout_seconds)
    if isinstance(wait_initial_ms, bool) or not isinstance(wait_initial_ms, int) or wait_initial_ms < 0:
        raise ValueError("wait_initial_ms must be an int >= 0")

    norm_args = runtime.normalize_argv(argv)
    norm_cwd = runtime.normalize_path(cwd)
    if norm_cwd is not None:
        if not os.path.exists(norm_cwd):
            raise FileNotFoundError(f"Working directory does not exist: {norm_cwd}")
        if not os.path.isdir(norm_cwd):
            raise NotADirectoryError(f"Working directory is not a directory: {norm_cwd}")

    child_env = runtime.build_child_environment(env)
    resolved_exe = runtime.resolve_executable(executable, env=child_env)
    child_env, py_utf8_applied = runtime.apply_python_encoding_defaults(
        resolved_exe, child_env
    )
    final_argv, ps_bootstrapped = runtime.prepare_powershell_argv(
        resolved_exe,
        norm_args,
        enable_bootstrap=bootstrap_powershell_utf8,
    )

    if mode == "pty" and not conpty.is_conpty_available():
        return {
            "ok": False,
            "error": "conpty_unavailable",
            "mode": mode,
            "executable": resolved_exe,
        }

    job: job_object.JobObject | None = None
    job_meta: dict[str, Any] = {
        "capabilities": job_object.probe_job_capabilities(),
        "job_created": False,
        "kill_on_job_close": False,
        "fallback_reason": "disabled_by_caller" if not use_job_object else None,
    }
    if use_job_object:
        job, job_meta = job_object.create_session_job(kill_on_job_close=True)

    session_id = uuid.uuid4().hex[:16]
    session = TerminalSession(
        session_id=session_id,
        executable=resolved_exe,
        argv=final_argv,
        cwd=norm_cwd,
        mode=mode,
        timeout_seconds=timeout,
        ring_buffer_bytes=ring_buffer_bytes,
        ps_bootstrapped=ps_bootstrapped,
        py_utf8_applied=py_utf8_applied,
        job_meta=job_meta,
        owner_agent=owner_agent,
        run_id=run_id,
        task_id=task_id,
    )

    mgr = _get_manager(create=True)
    assert mgr is not None

    try:
        if mode == "pty":
            backend: conpty.ConPtyProcess | conpty.Win32PipeProcess = conpty.ConPtyProcess(
                resolved_exe,
                final_argv,
                cwd=norm_cwd,
                env=child_env,
                cols=cols,
                rows=rows,
                on_output=session._on_output,
                on_eof=session._on_eof,
                job=job,
            )
        else:
            backend = conpty.Win32PipeProcess(
                resolved_exe,
                final_argv,
                cwd=norm_cwd,
                env=child_env,
                on_output=session._on_output,
                on_eof=session._on_eof,
                on_stderr=session._on_stderr,
                on_stderr_eof=session._on_stderr_eof,
                job=job,
            )
    except Exception:
        if job is not None and not job.closed:
            job.close()
        raise

    try:
        mgr.register(session)
    except Exception:
        backend.close(terminate=True)
        raise

    session.attach_backend(backend)

    initial_wait = wait_initial_ms
    if timeout is not None:
        initial_wait = min(initial_wait, int(timeout * 1000))
    session.wait_until_settled(
        start_combined=0,
        wait_ms=initial_wait,
        require_newline_for_prompt=False,
        max_bytes=runtime.DEFAULT_READ_MAX_BYTES,
    )

    combined_snap = session.combined_ring.read_text(
        cursor=0, max_bytes=runtime.DEFAULT_READ_MAX_BYTES
    )
    stdout_snap = (
        session.stdout_ring.read_text(cursor=0, max_bytes=runtime.DEFAULT_READ_MAX_BYTES)
        if session.separate_stderr
        else combined_snap
    )
    stderr_snap = (
        session.stderr_ring.read_text(cursor=0, max_bytes=runtime.DEFAULT_READ_MAX_BYTES)
        if session.stderr_ring is not None
        else {
            "text": "",
            "cursor": 0,
            "next_cursor": 0,
            "has_more": False,
            "total_bytes": 0,
        }
    )
    prompt_info = session.detect_prompt()

    return {
        "ok": True,
        "session_id": session_id,
        "pid": session.pid,
        "mode": mode,
        "separate_stderr": session.separate_stderr,
        "executable": resolved_exe,
        "argv": list(final_argv),
        "cwd": norm_cwd,
        "status": session.status,
        "exit_code": session.exit_code,
        "output": combined_snap["text"],
        "cursor": combined_snap["cursor"],
        "next_cursor": combined_snap["next_cursor"],
        "has_more": combined_snap["has_more"],
        "truncated": combined_snap["truncated"],
        "stdout": stdout_snap["text"],
        "stdout_cursor": stdout_snap["cursor"],
        "next_stdout_cursor": stdout_snap["next_cursor"],
        "stdout_has_more": stdout_snap["has_more"],
        "stdout_total_bytes": stdout_snap["total_bytes"],
        "stderr": stderr_snap["text"],
        "stderr_cursor": stderr_snap["cursor"],
        "next_stderr_cursor": stderr_snap["next_cursor"],
        "stderr_has_more": stderr_snap["has_more"],
        "stderr_total_bytes": stderr_snap["total_bytes"],
        "prompt_detected": prompt_info["detected"],
        "prompt": prompt_info,
        "job_assigned": session.job_assigned,
        "kill_on_job_close": bool(job_meta.get("kill_on_job_close", False)),
        "powershell_utf8_bootstrapped": ps_bootstrapped,
        "python_utf8_defaults_applied": py_utf8_applied,
        "wrapped_via_cmd": backend.wrapped_via_cmd,
        "ring_capacity_bytes": session.ring_capacity_bytes,
        "timeout_seconds": timeout,
        "idle_timeout_seconds": timeout,
        "created_at": session.created_at,
    }


def interact_with_process(
    session_id: str,
    input_text: str,
    *,
    wait_ms: int = 250,
    max_bytes: int = runtime.DEFAULT_READ_MAX_BYTES,
    normalize_pty_newlines: bool = True,
) -> dict[str, Any]:
    """Write UTF-8 text to a running session and return incremental combined/stdout/stderr."""
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id must be a non-empty str")
    if not isinstance(input_text, str):
        raise TypeError("input_text must be str")
    if isinstance(wait_ms, bool) or not isinstance(wait_ms, int) or wait_ms < 0:
        raise ValueError("wait_ms must be an int >= 0")
    _validate_max_bytes(max_bytes)

    mgr = _get_manager(create=False)
    session = mgr.get(session_id) if mgr is not None else None
    if session is None:
        return {"ok": False, "error": "session_not_found", "session_id": session_id}

    if session.status != "running" or session._backend is None:
        return {
            "ok": False,
            "error": "session_not_running",
            "session_id": session_id,
            "status": session.status,
            "exit_code": session.exit_code,
        }

    payload_text = input_text
    if session.mode == "pty" and normalize_pty_newlines:
        payload_text = payload_text.replace("\r\n", "\n").replace("\n", "\r\n")

    start_combined = session.combined_ring.total_bytes
    start_stdout = session.stdout_ring.total_bytes if session.separate_stderr else start_combined
    start_stderr = session.stderr_ring.total_bytes if session.stderr_ring is not None else 0

    session.touch()
    payload = payload_text.encode("utf-8")
    try:
        bytes_written = session._backend.write(payload)
    except OSError as exc:
        return {
            "ok": False,
            "error": "write_failed",
            "detail": str(exc),
            "session_id": session_id,
            "status": session.status,
            "exit_code": session.exit_code,
        }

    session.wait_until_settled(
        start_combined=start_combined,
        wait_ms=wait_ms,
        require_newline_for_prompt=True,
        max_bytes=max_bytes,
    )

    combined_snap = session.combined_ring.read_text(cursor=start_combined, max_bytes=max_bytes)
    stdout_snap = (
        session.stdout_ring.read_text(cursor=start_stdout, max_bytes=max_bytes)
        if session.separate_stderr
        else combined_snap
    )
    stderr_snap = (
        session.stderr_ring.read_text(cursor=start_stderr, max_bytes=max_bytes)
        if session.stderr_ring is not None
        else {"text": "", "cursor": 0, "next_cursor": 0, "has_more": False}
    )
    prompt_info = session.detect_prompt()

    return {
        "ok": True,
        "session_id": session_id,
        "mode": session.mode,
        "separate_stderr": session.separate_stderr,
        "pid": session.pid,
        "status": session.status,
        "exit_code": session.exit_code,
        "bytes_written": bytes_written,
        "output": combined_snap["text"],
        "cursor": combined_snap["cursor"],
        "next_cursor": combined_snap["next_cursor"],
        "has_more": combined_snap["has_more"],
        "truncated": combined_snap["truncated"],
        "stdout": stdout_snap["text"],
        "stdout_cursor": stdout_snap["cursor"],
        "next_stdout_cursor": stdout_snap["next_cursor"],
        "stdout_has_more": stdout_snap["has_more"],
        "stderr": stderr_snap["text"],
        "stderr_cursor": stderr_snap["cursor"],
        "next_stderr_cursor": stderr_snap["next_cursor"],
        "stderr_has_more": stderr_snap["has_more"],
        "prompt_detected": prompt_info["detected"],
        "prompt": prompt_info,
    }


def read_process_output(
    session_id: str,
    cursor: int = 0,
    max_bytes: int = runtime.DEFAULT_READ_MAX_BYTES,
    *,
    stream: str = "combined",
    stdout_cursor: int | None = None,
    stderr_cursor: int | None = None,
    wait_ms: int = 0,
) -> dict[str, Any]:
    """Read UTF-8-boundary-safe output from combined (default), stdout, or stderr ring."""
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id must be a non-empty str")
    _validate_cursor(cursor, "cursor")
    _validate_max_bytes(max_bytes)
    if stream not in _VALID_STREAMS:
        raise ValueError(f"stream must be one of {sorted(_VALID_STREAMS)}, got {stream!r}")
    if stdout_cursor is not None:
        _validate_cursor(stdout_cursor, "stdout_cursor")
    if stderr_cursor is not None:
        _validate_cursor(stderr_cursor, "stderr_cursor")
    if isinstance(wait_ms, bool) or not isinstance(wait_ms, int) or wait_ms < 0:
        raise ValueError("wait_ms must be an int >= 0")

    mgr = _get_manager(create=False)
    session = mgr.get(session_id) if mgr is not None else None
    if session is None:
        return {"ok": False, "error": "session_not_found", "session_id": session_id}

    if stream == "combined":
        primary_ring: runtime.BoundedByteRing | None = session.combined_ring
    elif stream == "stdout":
        primary_ring = session.stdout_ring
    else:
        primary_ring = session.stderr_ring

    if (
        wait_ms > 0
        and primary_ring is not None
        and primary_ring.total_bytes <= cursor
        and not primary_ring.eof
    ):
        primary_ring.wait_for_data(cursor, wait_ms / 1000.0)

    if primary_ring is not None:
        primary_snap = primary_ring.read_text(cursor=cursor, max_bytes=max_bytes)
    else:
        eof_now = session.combined_ring.eof
        primary_snap = {
            "cursor": cursor,
            "requested_cursor": cursor,
            "next_cursor": cursor,
            "text": "",
            "bytes_read": 0,
            "total_bytes": 0,
            "dropped_bytes": 0,
            "truncated": False,
            "has_more": False,
            "eof": eof_now,
        }

    # Resolve optional independent stdout/stderr views.
    if stream == "stdout":
        stdout_snap = primary_snap
    elif stdout_cursor is not None:
        stdout_snap = session.stdout_ring.read_text(cursor=stdout_cursor, max_bytes=max_bytes)
    elif stream == "combined" and cursor == 0:
        stdout_snap = (
            session.stdout_ring.read_text(cursor=0, max_bytes=max_bytes)
            if session.separate_stderr
            else primary_snap
        )
    else:
        s_total = session.stdout_ring.total_bytes
        stdout_snap = {
            "text": "",
            "cursor": s_total,
            "next_cursor": s_total,
            "has_more": False,
        }

    if stream == "stderr":
        stderr_snap = primary_snap
    elif session.stderr_ring is None:
        stderr_snap = {
            "text": "",
            "cursor": 0,
            "next_cursor": 0,
            "has_more": False,
        }
    elif stderr_cursor is not None:
        stderr_snap = session.stderr_ring.read_text(cursor=stderr_cursor, max_bytes=max_bytes)
    elif stream == "combined" and cursor == 0:
        stderr_snap = session.stderr_ring.read_text(cursor=0, max_bytes=max_bytes)
    else:
        e_total = session.stderr_ring.total_bytes
        stderr_snap = {
            "text": "",
            "cursor": e_total,
            "next_cursor": e_total,
            "has_more": False,
        }

    prompt_info = session.detect_prompt()

    return {
        "ok": True,
        "session_id": session_id,
        "mode": session.mode,
        "stream": stream,
        "separate_stderr": session.separate_stderr,
        "pid": session.pid,
        "status": session.status,
        "exit_code": session.exit_code,
        "cursor": primary_snap["cursor"],
        "requested_cursor": primary_snap["requested_cursor"],
        "next_cursor": primary_snap["next_cursor"],
        "output": primary_snap["text"],
        "bytes_read": primary_snap["bytes_read"],
        "total_bytes": primary_snap["total_bytes"],
        "dropped_bytes": primary_snap["dropped_bytes"],
        "truncated": primary_snap["truncated"],
        "has_more": primary_snap["has_more"],
        "eof": primary_snap["eof"],
        "stdout": stdout_snap["text"],
        "stdout_cursor": stdout_snap["cursor"],
        "next_stdout_cursor": stdout_snap["next_cursor"],
        "stdout_has_more": stdout_snap["has_more"],
        "stderr": stderr_snap["text"],
        "stderr_cursor": stderr_snap["cursor"],
        "next_stderr_cursor": stderr_snap["next_cursor"],
        "stderr_has_more": stderr_snap["has_more"],
        "combined_total_bytes": session.combined_ring.total_bytes,
        "stdout_total_bytes": session.stdout_ring.total_bytes,
        "stderr_total_bytes": (
            session.stderr_ring.total_bytes if session.stderr_ring is not None else 0
        ),
        "stdout_eof": (
            session.stdout_ring.eof if session.separate_stderr else session.combined_ring.eof
        ),
        "stderr_eof": (
            session.stderr_ring.eof
            if session.stderr_ring is not None
            else session.combined_ring.eof
        ),
        "prompt_detected": prompt_info["detected"],
        "prompt": prompt_info,
    }


def terminate_sessions_for_task(
    task_id: str | None = None,
    *,
    run_id: str | None = None,
    owner_agent: str | None = None,
    remove: bool = True,
    grace_seconds: float = 0.5,
) -> dict[str, Any]:
    """Terminate all terminal sessions matching the given provenance filters."""
    if task_id is None and run_id is None and owner_agent is None:
        raise ValueError("At least one of task_id, run_id, or owner_agent must be provided")
    mgr = _get_manager(create=False)
    if mgr is None:
        return {"ok": True, "terminated_count": 0, "session_ids": []}
    with mgr._lock:
        targets = [
            sid for sid, s in mgr._sessions.items()
            if (task_id is None or s.task_id == task_id)
            and (run_id is None or s.run_id == run_id)
            and (owner_agent is None or s.owner_agent == owner_agent)
        ]
    terminated: list[str] = []
    for sid in targets:
        res = terminate_session(sid, remove=remove, grace_seconds=grace_seconds)
        if res.get("ok"):
            terminated.append(sid)
    return {"ok": True, "terminated_count": len(terminated), "session_ids": terminated}


def list_sessions() -> dict[str, Any]:
    """List known terminal sessions lazily without initializing handles or processes."""
    mgr = _get_manager(create=False)
    if mgr is None:
        return {"ok": True, "count": 0, "active_count": 0, "sessions": []}
    summaries = [s.summary() for s in mgr.list_all()]
    active_count = sum(1 for item in summaries if item["status"] == "running")
    return {
        "ok": True,
        "count": len(summaries),
        "active_count": active_count,
        "sessions": summaries,
    }


def terminate_session(
    session_id: str,
    *,
    remove: bool = False,
    grace_seconds: float = 0.5,
) -> dict[str, Any]:
    """Terminate a session, clean up its Job Object and process tree, and drain handles."""
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id must be a non-empty str")

    mgr = _get_manager(create=False)
    session = mgr.get(session_id) if mgr is not None else None
    if session is None:
        return {"ok": False, "error": "session_not_found", "session_id": session_id}

    result = session.terminate(grace_seconds=grace_seconds)
    if remove and mgr is not None:
        mgr.remove(session_id)
    return result


def resize_session(session_id: str, cols: int, rows: int) -> dict[str, Any]:
    """Resize a ConPTY session (returns ok=False on pipe or stopped sessions)."""
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id must be a non-empty str")
    mgr = _get_manager(create=False)
    session = mgr.get(session_id) if mgr is not None else None
    if session is None:
        return {"ok": False, "error": "session_not_found", "session_id": session_id}
    if session._backend is None or session.status != "running":
        return {
            "ok": False,
            "error": "session_not_running",
            "session_id": session_id,
            "status": session.status,
        }
    resized = session._backend.resize(cols, rows)
    return {
        "ok": resized,
        "session_id": session_id,
        "mode": session.mode,
        "cols": cols,
        "rows": rows,
    }


def shutdown_all_sessions(*, grace_seconds: float = 0.5) -> dict[str, Any]:
    """Terminate and remove all active/cached terminal sessions (used on shutdown/atexit)."""
    mgr = _get_manager(create=False)
    if mgr is None:
        return {"ok": True, "terminated_count": 0}
    sessions = mgr.list_all()
    count = 0
    for sess in sessions:
        try:
            sess.terminate(grace_seconds=grace_seconds)
            count += 1
        except Exception:
            pass
        finally:
            mgr.remove(sess.session_id)
    return {"ok": True, "terminated_count": count}
