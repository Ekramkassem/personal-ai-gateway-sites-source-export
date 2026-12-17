"""Windows Job Object management with nested-job capability probing and graceful fallback.

Uses pure ctypes against kernel32.dll with lazy DLL initialization and explicit
argtypes/restype on every Win32 call. Never imposes privilege gates or path jails.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
import threading
import time
from typing import Any

if __package__:
    from . import proc
else:
    import proc  # type: ignore[no-redef]

JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

JobObjectBasicAccountingInformation = 1
JobObjectExtendedLimitInformation = 9

PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100

ERROR_ACCESS_DENIED = 5
ERROR_NOT_SUPPORTED = 50


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


_k32_lock = threading.Lock()
_k32_dll: Any = None
_cap_lock = threading.Lock()
_cap_cache: tuple[int, dict[str, Any]] | None = None


def _kernel32() -> Any:
    global _k32_dll
    if _k32_dll is not None:
        return _k32_dll
    with _k32_lock:
        if _k32_dll is not None:
            return _k32_dll
        if os.name != "nt":
            raise OSError("Windows kernel32 is only available on Windows")
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.GetCurrentProcess.argtypes = []
        dll.GetCurrentProcess.restype = wintypes.HANDLE

        dll.IsProcessInJob.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.BOOL),
        ]
        dll.IsProcessInJob.restype = wintypes.BOOL

        dll.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        dll.CreateJobObjectW.restype = wintypes.HANDLE

        dll.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        dll.QueryInformationJobObject.restype = wintypes.BOOL

        dll.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dll.SetInformationJobObject.restype = wintypes.BOOL

        dll.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        dll.AssignProcessToJobObject.restype = wintypes.BOOL

        dll.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        dll.TerminateJobObject.restype = wintypes.BOOL

        dll.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        dll.OpenProcess.restype = wintypes.HANDLE

        dll.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        dll.TerminateProcess.restype = wintypes.BOOL

        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        dll.CloseHandle.restype = wintypes.BOOL

        _k32_dll = dll
        return _k32_dll


def _is_elevated_fact() -> bool | None:
    """Read-only deployment diagnostic fact; never used as an execution gate."""
    if os.name != "nt":
        return None
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.IsUserAnAdmin.argtypes = []
        shell32.IsUserAnAdmin.restype = wintypes.BOOL
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return None


def _windows_version_tuple() -> tuple[int, int, int] | None:
    if os.name != "nt":
        return None
    try:
        v = sys.getwindowsversion()
        return (int(v.major), int(v.minor), int(v.build))
    except Exception:
        return None


def probe_job_capabilities(*, force_refresh: bool = False) -> dict[str, Any]:
    """Probe the current host GNE process context for Job Object & nested job support."""
    global _cap_cache
    pid = os.getpid()
    with _cap_lock:
        if not force_refresh and _cap_cache is not None and _cap_cache[0] == pid:
            return dict(_cap_cache[1])

    if os.name != "nt":
        result: dict[str, Any] = {
            "platform_windows": False,
            "pid": pid,
            "windows_version": None,
            "os_supports_nested_jobs": False,
            "current_process_in_job": False,
            "parent_job_limit_flags": None,
            "parent_allows_breakaway": False,
            "parent_allows_silent_breakaway": False,
            "can_create_job": False,
            "kill_on_job_close_supported": False,
            "nested_jobs_expected": False,
            "process_elevated": None,
        }
        with _cap_lock:
            _cap_cache = (pid, dict(result))
        return result

    k32 = _kernel32()
    win_ver = _windows_version_tuple()
    os_nested = bool(win_ver is not None and (win_ver[0], win_ver[1]) >= (6, 2))

    in_job_val = wintypes.BOOL(0)
    in_job_ok = bool(k32.IsProcessInJob(k32.GetCurrentProcess(), None, ctypes.byref(in_job_val)))
    current_in_job = bool(in_job_ok and in_job_val.value)

    parent_flags: int | None = None
    if current_in_job:
        ext = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        ret_len = wintypes.DWORD(0)
        if k32.QueryInformationJobObject(
            None,
            JobObjectExtendedLimitInformation,
            ctypes.byref(ext),
            ctypes.sizeof(ext),
            ctypes.byref(ret_len),
        ):
            parent_flags = int(ext.BasicLimitInformation.LimitFlags)

    allows_breakaway = bool(
        parent_flags is not None and (parent_flags & JOB_OBJECT_LIMIT_BREAKAWAY_OK)
    )
    allows_silent_breakaway = bool(
        parent_flags is not None and (parent_flags & JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK)
    )

    can_create_job = False
    kill_on_close_supported = False
    test_job = k32.CreateJobObjectW(None, None)
    if test_job:
        can_create_job = True
        try:
            ext_cfg = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            ext_cfg.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if k32.SetInformationJobObject(
                test_job,
                JobObjectExtendedLimitInformation,
                ctypes.byref(ext_cfg),
                ctypes.sizeof(ext_cfg),
            ):
                kill_on_close_supported = True
        finally:
            k32.CloseHandle(test_job)

    nested_expected = bool(
        can_create_job
        and (
            not current_in_job
            or os_nested
            or allows_breakaway
            or allows_silent_breakaway
        )
    )

    result = {
        "platform_windows": True,
        "pid": pid,
        "windows_version": list(win_ver) if win_ver is not None else None,
        "os_supports_nested_jobs": os_nested,
        "current_process_in_job": current_in_job,
        "parent_job_limit_flags": parent_flags,
        "parent_allows_breakaway": allows_breakaway,
        "parent_allows_silent_breakaway": allows_silent_breakaway,
        "can_create_job": can_create_job,
        "kill_on_job_close_supported": kill_on_close_supported,
        "nested_jobs_expected": nested_expected,
        "process_elevated": _is_elevated_fact(),
    }
    with _cap_lock:
        _cap_cache = (pid, dict(result))
    return result


class JobObject:
    """Thin pure-ctypes Windows Job Object wrapper with safe fallback state tracking."""

    def __init__(
        self,
        *,
        kill_on_job_close: bool = True,
        active_process_limit: int | None = None,
        job_memory_limit_bytes: int | None = None,
        name: str | None = None,
    ) -> None:
        if active_process_limit is not None:
            if isinstance(active_process_limit, bool) or not isinstance(active_process_limit, int):
                raise TypeError("active_process_limit must be an int or None")
            if active_process_limit < 1:
                raise ValueError("active_process_limit must be >= 1")
        if job_memory_limit_bytes is not None:
            if isinstance(job_memory_limit_bytes, bool) or not isinstance(job_memory_limit_bytes, int):
                raise TypeError("job_memory_limit_bytes must be an int or None")
            if job_memory_limit_bytes < 1:
                raise ValueError("job_memory_limit_bytes must be >= 1")

        k32 = _kernel32()
        handle = k32.CreateJobObjectW(None, name)
        if not handle:
            err = ctypes.get_last_error()
            raise ctypes.WinError(err)

        self._handle: int | None = int(handle)
        self._lock = threading.Lock()
        self.name = name
        self.kill_on_job_close_requested = bool(kill_on_job_close)
        self.kill_on_job_close_applied = False
        self.limits_applied: int = 0
        self.degraded_reason: str | None = None
        self.assigned_pids: list[int] = []

        self._configure_limits(
            kill_on_job_close=bool(kill_on_job_close),
            active_process_limit=active_process_limit,
            job_memory_limit_bytes=job_memory_limit_bytes,
        )

    def _configure_limits(
        self,
        *,
        kill_on_job_close: bool,
        active_process_limit: int | None,
        job_memory_limit_bytes: int | None,
    ) -> None:
        flags = 0
        if kill_on_job_close:
            flags |= JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if active_process_limit is not None:
            flags |= JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        if job_memory_limit_bytes is not None:
            flags |= JOB_OBJECT_LIMIT_JOB_MEMORY
        if flags == 0:
            return

        k32 = _kernel32()
        ext = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        ext.BasicLimitInformation.LimitFlags = flags
        if active_process_limit is not None:
            ext.BasicLimitInformation.ActiveProcessLimit = active_process_limit
        if job_memory_limit_bytes is not None:
            ext.JobMemoryLimit = job_memory_limit_bytes

        if k32.SetInformationJobObject(
            self._handle,
            JobObjectExtendedLimitInformation,
            ctypes.byref(ext),
            ctypes.sizeof(ext),
        ):
            self.limits_applied = flags
            self.kill_on_job_close_applied = kill_on_job_close
            return

        first_err = ctypes.get_last_error()
        # Retry with KILL_ON_JOB_CLOSE alone if optional limits were rejected by policy.
        if kill_on_job_close and flags != JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE:
            fallback_ext = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            fallback_ext.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if k32.SetInformationJobObject(
                self._handle,
                JobObjectExtendedLimitInformation,
                ctypes.byref(fallback_ext),
                ctypes.sizeof(fallback_ext),
            ):
                self.limits_applied = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                self.kill_on_job_close_applied = True
                self.degraded_reason = f"extended_limits_rejected:{first_err}"
                return

        self.degraded_reason = f"set_information_failed:{first_err}"

    @property
    def handle(self) -> int | None:
        with self._lock:
            return self._handle

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._handle is None

    def assign_process_handle(
        self,
        process_handle: int,
        *,
        pid: int | None = None,
    ) -> tuple[bool, int]:
        """Assign an open process handle to this Job Object; returns (assigned, winerror)."""
        with self._lock:
            if self._handle is None:
                return False, 6  # ERROR_INVALID_HANDLE
            k32 = _kernel32()
            ok = bool(k32.AssignProcessToJobObject(self._handle, wintypes.HANDLE(process_handle)))
            if ok:
                if pid is not None and pid not in self.assigned_pids:
                    self.assigned_pids.append(pid)
                return True, 0
            err = int(ctypes.get_last_error())
            if self.degraded_reason is None:
                self.degraded_reason = f"assign_failed:{err}"
            return False, err

    def assign_pid(self, pid: int) -> tuple[bool, int]:
        """Open a process by PID and assign it to this Job Object."""
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ValueError("pid must be a positive int")
        k32 = _kernel32()
        hproc = k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
        if not hproc:
            return False, int(ctypes.get_last_error())
        try:
            return self.assign_process_handle(int(hproc), pid=pid)
        finally:
            k32.CloseHandle(hproc)

    def active_process_count(self) -> int | None:
        """Query ActiveProcesses via JobObjectBasicAccountingInformation."""
        with self._lock:
            if self._handle is None:
                return None
            k32 = _kernel32()
            acct = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
            ret_len = wintypes.DWORD(0)
            ok = k32.QueryInformationJobObject(
                self._handle,
                JobObjectBasicAccountingInformation,
                ctypes.byref(acct),
                ctypes.sizeof(acct),
                ctypes.byref(ret_len),
            )
            if not ok:
                return None
            return int(acct.ActiveProcesses)

    def terminate(self, exit_code: int = 1) -> bool:
        """Terminate all processes inside this Job Object."""
        with self._lock:
            if self._handle is None:
                return False
            k32 = _kernel32()
            return bool(k32.TerminateJobObject(self._handle, wintypes.UINT(exit_code)))

    def wait_until_empty(
        self,
        timeout_seconds: float = 2.0,
        poll_interval: float = 0.02,
    ) -> int | None:
        """Wait until ActiveProcesses reaches 0 or timeout; returns None if query fails."""
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        while True:
            count = self.active_process_count()
            if count is None:
                return None
            if count == 0:
                return 0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return count
            time.sleep(min(poll_interval, remaining))

    def close(self) -> None:
        """Idempotently close the Job Object handle."""
        with self._lock:
            h = self._handle
            self._handle = None
        if h is not None:
            _kernel32().CloseHandle(wintypes.HANDLE(h))

    def info(self) -> dict[str, Any]:
        with self._lock:
            closed = self._handle is None
            assigned = list(self.assigned_pids)
        return {
            "closed": closed,
            "kill_on_job_close_requested": self.kill_on_job_close_requested,
            "kill_on_job_close_applied": self.kill_on_job_close_applied,
            "limits_applied": self.limits_applied,
            "degraded_reason": self.degraded_reason,
            "assigned_pids": assigned,
            "active_processes": None if closed else self.active_process_count(),
        }

    def __enter__(self) -> JobObject:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def create_session_job(
    *,
    kill_on_job_close: bool = True,
    active_process_limit: int | None = None,
    job_memory_limit_bytes: int | None = None,
) -> tuple[JobObject | None, dict[str, Any]]:
    """Probe capability and create a session Job Object with graceful fallback."""
    caps = probe_job_capabilities()
    if not caps["can_create_job"]:
        return None, {
            "capabilities": caps,
            "job_created": False,
            "kill_on_job_close": False,
            "fallback_reason": "create_job_object_unavailable",
        }
    try:
        job = JobObject(
            kill_on_job_close=kill_on_job_close,
            active_process_limit=active_process_limit,
            job_memory_limit_bytes=job_memory_limit_bytes,
        )
    except OSError as exc:
        return None, {
            "capabilities": caps,
            "job_created": False,
            "kill_on_job_close": False,
            "fallback_reason": f"create_job_failed:{exc}",
        }
    return job, {
        "capabilities": caps,
        "job_created": True,
        "kill_on_job_close": job.kill_on_job_close_applied,
        "fallback_reason": job.degraded_reason,
    }


def cleanup_job_and_process(
    pid: int | None,
    job: JobObject | None = None,
    *,
    process_handle: int | None = None,
    grace_seconds: float = 0.5,
    job_assigned: bool = False,
    min_create_time: float | None = None,
) -> dict[str, Any]:
    """Terminate a process tree via JobObject when verified, falling back to tree cleanup."""
    accounting_unknown = False
    term_ok = False
    if job is not None and not job.closed and job_assigned:
        term_ok = job.terminate(1)
        remaining = job.wait_until_empty(timeout_seconds=min(max(grace_seconds, 0.5), 2.0))
        job.close()
        if term_ok and remaining == 0:
            return {
                "ok": True,
                "method": "job_object",
                "terminated": True,
                "remaining_processes": 0,
                "job_closed": True,
            }
        if remaining is None:
            accounting_unknown = True
        # Job termination left survivors, failed, or accounting was unknown; fall through.

    if job is not None and not job.closed:
        job.close()

    tree_result: dict[str, Any] | None = None
    if pid is not None and pid > 4 and pid != os.getpid():
        tree_result = proc.terminate_process_tree(
            pid, grace_seconds=grace_seconds, min_create_time=min_create_time
        )

    if (
        process_handle is not None
        and os.name == "nt"
        and (tree_result is None or tree_result.get("remaining_processes", 0) > 0)
    ):
        try:
            _kernel32().TerminateProcess(wintypes.HANDLE(process_handle), 1)
        except Exception:
            pass

    if tree_result is not None:
        result: dict[str, Any] = {
            "ok": bool(tree_result.get("ok", False)),
            "method": tree_result.get("method", "psutil_tree"),
            "terminated": bool(tree_result.get("ok", False)),
            "remaining_processes": int(tree_result.get("remaining_processes", 0)),
            "job_closed": True,
            "tree": tree_result,
        }
        if accounting_unknown:
            result["job_accounting_unknown"] = True
        return result

    if accounting_unknown:
        return {
            "ok": False,
            "method": "job_object_unverified",
            "terminated": bool(term_ok),
            "remaining_processes": None,
            "job_closed": True,
            "job_accounting_unknown": True,
        }

    return {
        "ok": True,
        "method": "handle_only",
        "terminated": True,
        "remaining_processes": 0,
        "job_closed": True,
    }
