"""Process inspection and creation-time-verified termination for GNE.

Dual-runtime resilient: uses psutil when available and falls back automatically to
a pure-ctypes Win32 Toolhelp32/kernel32 backend when psutil is absent (e.g., MotherDuck
Python 3.14 runtime). In the win32_ctypes fallback, `username` and `cmdline` are
returned as `None` (no remote PEB reads), while `pid`, `ppid`, `name`, `status`,
`exe` image path, `create_time`, and `memory_rss_bytes` remain populated.
Zero import side effects; never imports gateway_v* or workflow. No approval gates.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import os
import threading
from typing import Any

_psutil_lock = threading.Lock()
_psutil_checked = False
_psutil_mod: Any = None

_k32_lock = threading.Lock()
_k32_dll: Any = None
_mem_fn: Any = None
_mem_fn_checked = False

TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0x00000000
STILL_ACTIVE = 259
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
_EPOCH_DIFF_100NS = 116444736000000000


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _get_psutil() -> Any:
    global _psutil_checked, _psutil_mod
    if _psutil_checked:
        return _psutil_mod
    with _psutil_lock:
        if not _psutil_checked:
            try:
                import psutil  # lazy import to keep cold load fast

                _psutil_mod = psutil
            except ImportError:
                _psutil_mod = None
            _psutil_checked = True
        return _psutil_mod


def _win32_k32() -> Any:
    global _k32_dll, _mem_fn, _mem_fn_checked
    if _k32_dll is not None:
        return _k32_dll
    with _k32_lock:
        if _k32_dll is not None:
            return _k32_dll
        if os.name != "nt":
            raise OSError("Win32 process fallback is only available on Windows")
        dll = ctypes.WinDLL("kernel32", use_last_error=True)

        dll.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        dll.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

        dll.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        dll.Process32FirstW.restype = wintypes.BOOL

        dll.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        dll.Process32NextW.restype = wintypes.BOOL

        dll.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        dll.OpenProcess.restype = wintypes.HANDLE

        dll.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
        ]
        dll.GetProcessTimes.restype = wintypes.BOOL

        dll.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        dll.QueryFullProcessImageNameW.restype = wintypes.BOOL

        dll.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        dll.TerminateProcess.restype = wintypes.BOOL

        dll.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        dll.WaitForSingleObject.restype = wintypes.DWORD

        dll.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        dll.GetExitCodeProcess.restype = wintypes.BOOL

        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        dll.CloseHandle.restype = wintypes.BOOL

        if not _mem_fn_checked:
            fn = getattr(dll, "K32GetProcessMemoryInfo", None)
            if fn is None:
                try:
                    psapi = ctypes.WinDLL("psapi", use_last_error=True)
                    fn = getattr(psapi, "GetProcessMemoryInfo", None)
                except OSError:
                    fn = None
            if fn is not None:
                fn.argtypes = [
                    wintypes.HANDLE,
                    ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
                    wintypes.DWORD,
                ]
                fn.restype = wintypes.BOOL
            _mem_fn = fn
            _mem_fn_checked = True

        _k32_dll = dll
        return _k32_dll


def _validate_pid(pid: int, *, allow_self: bool = False) -> int:
    if isinstance(pid, bool) or not isinstance(pid, int):
        raise TypeError("pid must be an int")
    if pid <= 0:
        raise ValueError("pid must be a positive integer")
    if not allow_self:
        if pid <= 4:
            raise ValueError(f"Refusing to terminate protected system pid {pid}")
        if pid == os.getpid():
            raise ValueError("Refusing to terminate current process")
    return pid


def _validate_create_time(create_time: float) -> float:
    if isinstance(create_time, bool) or not isinstance(create_time, (int, float)):
        raise TypeError("create_time must be a float")
    value = float(create_time)
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError("create_time must be a finite positive timestamp")
    return value


def _filetime_to_unix(ft: FILETIME) -> float:
    ticks = (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)
    if ticks <= _EPOCH_DIFF_100NS:
        return 0.0
    return (ticks - _EPOCH_DIFF_100NS) / 10_000_000.0


def _win32_toolhelp_entries() -> list[tuple[int, int, str]]:
    k32 = _win32_k32()
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    entries: list[tuple[int, int, str]] = []
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            entries.append((int(pe.th32ProcessID), int(pe.th32ParentProcessID), str(pe.szExeFile)))
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)
    return entries


def _win32_query_handle(hproc: int, *, k32: Any) -> tuple[float | None, int | None, str | None, bool]:
    """Return (create_time, memory_rss_bytes, exe, alive) for an open process handle."""
    alive = True
    code = wintypes.DWORD(0)
    if k32.GetExitCodeProcess(wintypes.HANDLE(hproc), ctypes.byref(code)):
        if code.value != STILL_ACTIVE:
            alive = False

    ct: float | None = None
    c_ft, e_ft, k_ft, u_ft = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    if k32.GetProcessTimes(
        wintypes.HANDLE(hproc),
        ctypes.byref(c_ft),
        ctypes.byref(e_ft),
        ctypes.byref(k_ft),
        ctypes.byref(u_ft),
    ):
        val = _filetime_to_unix(c_ft)
        if val > 0.0:
            ct = val

    rss: int | None = None
    if _mem_fn is not None:
        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        if _mem_fn(wintypes.HANDLE(hproc), ctypes.byref(pmc), pmc.cb):
            rss = int(pmc.WorkingSetSize)

    exe: str | None = None
    buf_len = wintypes.DWORD(1024)
    buf = ctypes.create_unicode_buffer(1024)
    if k32.QueryFullProcessImageNameW(wintypes.HANDLE(hproc), 0, buf, ctypes.byref(buf_len)):
        exe = buf.value

    return ct, rss, exe, alive


def _win32_snapshot_entry(pid: int, ppid: int | None, name: str | None) -> dict[str, Any]:
    k32 = _win32_k32()
    ct: float | None = None
    rss: int | None = None
    exe: str | None = None
    status: str | None = "running"
    hproc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if hproc:
        try:
            ct, rss, exe, alive = _win32_query_handle(int(hproc), k32=k32)
            status = "running" if alive else "exited"
        finally:
            k32.CloseHandle(hproc)
    return {
        "pid": pid,
        "ppid": ppid,
        "name": name,
        "status": status,
        "username": None,
        "create_time": ct,
        "memory_rss_bytes": rss,
        "cmdline": None,
        "exe": exe,
    }


def _snapshot_process(proc: Any, *, psutil: Any, include_cmdline: bool = True) -> dict[str, Any] | None:
    try:
        with proc.oneshot():
            pid = proc.pid
            try:
                name = proc.name()
            except (psutil.AccessDenied, psutil.ZombieProcess):
                name = None
            try:
                ppid = proc.ppid()
            except (psutil.AccessDenied, psutil.ZombieProcess):
                ppid = None
            try:
                status = proc.status()
            except (psutil.AccessDenied, psutil.ZombieProcess):
                status = None
            try:
                username = proc.username()
            except (psutil.AccessDenied, psutil.ZombieProcess):
                username = None
            try:
                create_time = float(proc.create_time())
            except (psutil.AccessDenied, psutil.ZombieProcess):
                create_time = None
            try:
                mem_rss = int(proc.memory_info().rss)
            except (psutil.AccessDenied, psutil.ZombieProcess):
                mem_rss = None
            cmdline: list[str] | None = None
            if include_cmdline:
                try:
                    cmdline = proc.cmdline()
                except (psutil.AccessDenied, psutil.ZombieProcess):
                    cmdline = None
            try:
                exe = proc.exe()
            except (psutil.AccessDenied, psutil.ZombieProcess):
                exe = None
        return {
            "pid": pid,
            "ppid": ppid,
            "name": name,
            "status": status,
            "username": username,
            "create_time": create_time,
            "memory_rss_bytes": mem_rss,
            "cmdline": cmdline,
            "exe": exe,
        }
    except psutil.NoSuchProcess:
        return None


def list_processes(
    *,
    name_filter: str | None = None,
    pid: int | None = None,
    include_cmdline: bool = False,
    limit: int = 256,
) -> dict[str, Any]:
    """List running processes as JSON-serializable dicts (psutil or pure-ctypes Win32 fallback)."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be an int >= 1")
    if name_filter is not None and not isinstance(name_filter, str):
        raise TypeError("name_filter must be str or None")
    if pid is not None:
        _validate_pid(pid, allow_self=True)

    needle = name_filter.lower() if name_filter else None
    psutil = _get_psutil()
    matched: list[dict[str, Any]] = []

    if psutil is not None and (include_cmdline or pid is not None or os.name != "nt"):
        backend = "psutil"
        if pid is not None:
            try:
                snap = _snapshot_process(
                    psutil.Process(pid),
                    psutil=psutil,
                    include_cmdline=include_cmdline,
                )
                if snap is not None and (
                    needle is None or needle in (snap.get("name") or "").lower()
                ):
                    matched.append(snap)
            except psutil.NoSuchProcess:
                pass
        else:
            for proc in psutil.process_iter():
                if needle is not None:
                    try:
                        pname = proc.name()
                    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                        continue
                    if needle not in pname.lower():
                        continue
                snap = _snapshot_process(proc, psutil=psutil, include_cmdline=include_cmdline)
                if snap is None:
                    continue
                if needle is not None and needle not in (snap.get("name") or "").lower():
                    continue
                matched.append(snap)
    else:
        backend = "win32_ctypes"
        for entry_pid, entry_ppid, entry_name in _win32_toolhelp_entries():
            if pid is not None and entry_pid != pid:
                continue
            if needle is not None and needle not in entry_name.lower():
                continue
            matched.append(_win32_snapshot_entry(entry_pid, entry_ppid, entry_name))

    matched.sort(key=lambda item: item["pid"])
    total_matched = len(matched)
    truncated = total_matched > limit
    if truncated:
        matched = matched[:limit]

    return {
        "ok": True,
        "backend": backend,
        "count": len(matched),
        "total_matched": total_matched,
        "truncated": truncated,
        "processes": matched,
    }


def get_process_info(pid: int, *, include_cmdline: bool = True) -> dict[str, Any]:
    """Return detailed JSON-serializable info for a single PID."""
    _validate_pid(pid, allow_self=True)
    psutil = _get_psutil()
    if psutil is not None and (include_cmdline or pid is not None or os.name != "nt"):
        try:
            proc = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return {"ok": False, "error": "process_not_found", "pid": pid}
        snap = _snapshot_process(proc, psutil=psutil, include_cmdline=include_cmdline)
        if snap is None:
            return {"ok": False, "error": "process_not_found", "pid": pid}
        return {"ok": True, "backend": "psutil", "process": snap}

    for entry_pid, entry_ppid, entry_name in _win32_toolhelp_entries():
        if entry_pid == pid:
            snap = _win32_snapshot_entry(entry_pid, entry_ppid, entry_name)
            return {"ok": True, "backend": "win32_ctypes", "process": snap}
    return {"ok": False, "error": "process_not_found", "pid": pid}


def _win32_descendant_pids(
    root_pid: int,
    *,
    min_create_time: float | None = None,
) -> list[int]:
    entries = _win32_toolhelp_entries()
    children_by_ppid: dict[int, list[int]] = {}
    all_pids: set[int] = set()
    for p, pp, _ in entries:
        all_pids.add(p)
        children_by_ppid.setdefault(pp, []).append(p)

    k32 = _win32_k32()
    cutoff_ct: float | None = min_create_time
    if root_pid in all_pids:
        hroot = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, root_pid)
        if hroot:
            try:
                root_ct, _, _, _ = _win32_query_handle(int(hroot), k32=k32)
                if root_ct is not None:
                    cutoff_ct = root_ct
            finally:
                k32.CloseHandle(hroot)

    # Walk descendants even if root_pid has already exited (ParentProcessId stays root_pid).
    descendants: list[int] = []
    seen = {root_pid}
    queue = [root_pid]
    while queue:
        cur = queue.pop(0)
        for child_pid in children_by_ppid.get(cur, ()):
            if child_pid in seen or child_pid <= 4:
                continue
            if cutoff_ct is not None:
                hc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, child_pid)
                if hc:
                    try:
                        child_ct, _, _, _ = _win32_query_handle(int(hc), k32=k32)
                    finally:
                        k32.CloseHandle(hc)
                    if child_ct is not None and child_ct + 0.05 < cutoff_ct:
                        # Skip unrelated PID reuse older than parent.
                        continue
            seen.add(child_pid)
            descendants.append(child_pid)
            queue.append(child_pid)
    return descendants


def _psutil_orphaned_descendants(
    root_pid: int,
    *,
    psutil: Any,
    min_create_time: float | None = None,
) -> list[Any]:
    """Find surviving descendants when the root PID has already exited."""
    by_ppid: dict[int, list[tuple[Any, float | None]]] = {}
    for p in psutil.process_iter():
        try:
            with p.oneshot():
                pid = p.pid
                if pid <= 4 or pid == root_pid:
                    continue
                ppid = p.ppid()
                try:
                    ct: float | None = float(p.create_time())
                except (psutil.AccessDenied, psutil.ZombieProcess):
                    ct = None
            by_ppid.setdefault(ppid, []).append((p, ct))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    descendants: list[Any] = []
    seen = {root_pid}
    queue = [root_pid]
    while queue:
        cur = queue.pop(0)
        for proc_obj, ct in by_ppid.get(cur, ()):
            cpid = proc_obj.pid
            if cpid in seen:
                continue
            if min_create_time is not None and ct is not None and ct + 0.05 < min_create_time:
                continue
            seen.add(cpid)
            descendants.append(proc_obj)
            queue.append(cpid)
    return descendants


def list_descendants(pid: int, *, min_create_time: float | None = None) -> list[int]:
    """Return sorted descendant PIDs of the target PID (works even after root exit)."""
    _validate_pid(pid, allow_self=True)
    psutil = _get_psutil()
    if psutil is not None:
        try:
            proc = psutil.Process(pid)
            children = proc.children(recursive=True)
            return sorted(c.pid for c in children)
        except psutil.NoSuchProcess:
            return sorted(
                p.pid
                for p in _psutil_orphaned_descendants(
                    pid, psutil=psutil, min_create_time=min_create_time
                )
            )
        except psutil.AccessDenied:
            return []
    return sorted(_win32_descendant_pids(pid, min_create_time=min_create_time))


def _win32_terminate_process_tree(
    pid: int,
    *,
    grace_seconds: float,
    min_create_time: float | None = None,
) -> dict[str, Any]:
    k32 = _win32_k32()
    entries = {p for p, _, _ in _win32_toolhelp_entries()}
    root_alive = pid in entries
    descendants = _win32_descendant_pids(pid, min_create_time=min_create_time)
    if not root_alive and not descendants:
        return {
            "ok": True,
            "backend": "win32_ctypes",
            "pid": pid,
            "method": "already_exited",
            "terminated_pids": [],
            "killed_pids": [],
            "remaining_pids": [],
            "remaining_processes": 0,
        }

    targets = list(reversed(descendants)) + ([pid] if root_alive else [])
    killed_pids: list[int] = []
    remaining_pids: list[int] = []
    wait_ms = max(50, min(int(max(grace_seconds, 0.2) * 1000), 1000))

    for target_pid in targets:
        if target_pid <= 4 or target_pid == os.getpid():
            continue
        hproc = k32.OpenProcess(
            PROCESS_TERMINATE | SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            target_pid,
        )
        if not hproc:
            err = int(ctypes.get_last_error())
            if err == ERROR_ACCESS_DENIED:
                remaining_pids.append(target_pid)
            continue
        try:
            code = wintypes.DWORD(0)
            if k32.GetExitCodeProcess(hproc, ctypes.byref(code)) and code.value != STILL_ACTIVE:
                continue
            if k32.TerminateProcess(hproc, 1):
                killed_pids.append(target_pid)
                wait_res = k32.WaitForSingleObject(hproc, wait_ms)
                if wait_res != WAIT_OBJECT_0:
                    remaining_pids.append(target_pid)
            else:
                if k32.GetExitCodeProcess(hproc, ctypes.byref(code)) and code.value == STILL_ACTIVE:
                    remaining_pids.append(target_pid)
        finally:
            k32.CloseHandle(hproc)

    return {
        "ok": len(remaining_pids) == 0,
        "backend": "win32_ctypes",
        "pid": pid,
        "method": "win32_tree",
        "terminated_pids": [],
        "killed_pids": killed_pids,
        "remaining_pids": sorted(remaining_pids),
        "remaining_processes": len(remaining_pids),
    }


def terminate_process_tree(
    pid: int,
    *,
    grace_seconds: float = 0.5,
    min_create_time: float | None = None,
) -> dict[str, Any]:
    """Terminate a process and all its descendants (even if root exited), escalating to kill."""
    _validate_pid(pid, allow_self=False)
    if isinstance(grace_seconds, bool) or not isinstance(grace_seconds, (int, float)):
        raise TypeError("grace_seconds must be numeric")
    grace = float(grace_seconds)
    if not math.isfinite(grace) or grace < 0.0:
        raise ValueError("grace_seconds must be finite and >= 0")

    psutil = _get_psutil()
    if psutil is None:
        return _win32_terminate_process_tree(
            pid, grace_seconds=grace, min_create_time=min_create_time
        )

    root: Any = None
    try:
        root = psutil.Process(pid)
    except psutil.NoSuchProcess:
        root = None

    if root is not None:
        try:
            descendants = root.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            descendants = _psutil_orphaned_descendants(
                pid, psutil=psutil, min_create_time=min_create_time
            )
    else:
        descendants = _psutil_orphaned_descendants(
            pid, psutil=psutil, min_create_time=min_create_time
        )

    if root is None and not descendants:
        return {
            "ok": True,
            "backend": "psutil",
            "pid": pid,
            "method": "already_exited",
            "terminated_pids": [],
            "killed_pids": [],
            "remaining_pids": [],
            "remaining_processes": 0,
        }

    # Terminate children bottom-up before root so wrappers cannot respawn them.
    targets = list(reversed(descendants)) + ([root] if root is not None else [])
    terminated_pids: list[int] = []
    killed_pids: list[int] = []
    alive_targets: list[Any] = []

    for proc in targets:
        try:
            proc.terminate()
            terminated_pids.append(proc.pid)
            alive_targets.append(proc)
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            alive_targets.append(proc)

    _, still_alive = psutil.wait_procs(alive_targets, timeout=grace)
    if still_alive:
        for proc in still_alive:
            try:
                proc.kill()
                killed_pids.append(proc.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        _, still_alive = psutil.wait_procs(still_alive, timeout=min(max(grace, 0.2), 0.5))

    remaining_pids = sorted(p.pid for p in still_alive)
    return {
        "ok": len(remaining_pids) == 0,
        "backend": "psutil",
        "pid": pid,
        "method": "psutil_tree",
        "terminated_pids": terminated_pids,
        "killed_pids": killed_pids,
        "remaining_pids": remaining_pids,
        "remaining_processes": len(remaining_pids),
    }


def _win32_kill_process(
    pid: int,
    expected_ts: float,
    *,
    tree: bool,
    grace: float,
    tol: float,
) -> dict[str, Any]:
    k32 = _win32_k32()
    hproc = k32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE | SYNCHRONIZE,
        False,
        pid,
    )
    if not hproc:
        err = int(ctypes.get_last_error())
        if err == ERROR_ACCESS_DENIED:
            # Check read-only handle so mismatch can still be reported cleanly.
            h_ro = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if h_ro:
                try:
                    actual_ts, _, _, alive = _win32_query_handle(int(h_ro), k32=k32)
                finally:
                    k32.CloseHandle(h_ro)
                if not alive:
                    return {
                        "ok": False,
                        "error": "process_not_found",
                        "pid": pid,
                        "expected_create_time": expected_ts,
                    }
                if actual_ts is not None and abs(actual_ts - expected_ts) > tol:
                    return {
                        "ok": False,
                        "error": "create_time_mismatch",
                        "pid": pid,
                        "expected_create_time": expected_ts,
                        "actual_create_time": actual_ts,
                        "tolerance_seconds": tol,
                    }
            return {
                "ok": False,
                "error": "access_denied",
                "pid": pid,
                "expected_create_time": expected_ts,
            }
        return {
            "ok": False,
            "error": "process_not_found",
            "pid": pid,
            "expected_create_time": expected_ts,
        }

    try:
        actual_ts, _, _, alive = _win32_query_handle(int(hproc), k32=k32)
        if not alive:
            return {
                "ok": False,
                "error": "process_not_found",
                "pid": pid,
                "expected_create_time": expected_ts,
            }
        if actual_ts is None:
            return {
                "ok": False,
                "error": "create_time_unavailable",
                "pid": pid,
                "expected_create_time": expected_ts,
            }
        if abs(actual_ts - expected_ts) > tol:
            return {
                "ok": False,
                "error": "create_time_mismatch",
                "pid": pid,
                "expected_create_time": expected_ts,
                "actual_create_time": actual_ts,
                "tolerance_seconds": tol,
            }

        if tree:
            res = _win32_terminate_process_tree(pid, grace_seconds=grace)
            res["create_time"] = actual_ts
            return res

        if not k32.TerminateProcess(hproc, 1):
            err = int(ctypes.get_last_error())
            code = wintypes.DWORD(0)
            if k32.GetExitCodeProcess(hproc, ctypes.byref(code)) and code.value != STILL_ACTIVE:
                return {
                    "ok": True,
                    "backend": "win32_ctypes",
                    "pid": pid,
                    "create_time": actual_ts,
                    "method": "already_exited",
                    "terminated_pids": [],
                    "killed_pids": [],
                    "remaining_pids": [],
                    "remaining_processes": 0,
                }
            return {
                "ok": False,
                "error": "access_denied" if err == ERROR_ACCESS_DENIED else "terminate_failed",
                "winerror": err,
                "pid": pid,
                "create_time": actual_ts,
            }

        wait_ms = max(200, min(int(max(grace, 0.2) * 1000), 2000))
        wait_res = k32.WaitForSingleObject(hproc, wait_ms)
        remaining = [] if wait_res == WAIT_OBJECT_0 else [pid]
        return {
            "ok": len(remaining) == 0,
            "backend": "win32_ctypes",
            "pid": pid,
            "create_time": actual_ts,
            "method": "win32_terminate",
            "terminated_pids": [],
            "killed_pids": [pid],
            "remaining_pids": remaining,
            "remaining_processes": len(remaining),
        }
    finally:
        k32.CloseHandle(hproc)


def kill_process(
    pid: int,
    create_time: float,
    *,
    tree: bool = False,
    force: bool = False,
    grace_seconds: float = 0.5,
    tolerance_seconds: float = 0.5,
) -> dict[str, Any]:
    """Kill a process after verifying its creation timestamp to guard against PID reuse."""
    _validate_pid(pid, allow_self=False)
    expected_ts = _validate_create_time(create_time)
    if isinstance(tolerance_seconds, bool) or not isinstance(tolerance_seconds, (int, float)):
        raise TypeError("tolerance_seconds must be numeric")
    tol = float(tolerance_seconds)
    if not math.isfinite(tol) or tol < 0.0:
        raise ValueError("tolerance_seconds must be finite and >= 0")

    if isinstance(grace_seconds, bool) or not isinstance(grace_seconds, (int, float)):
        raise TypeError("grace_seconds must be numeric")
    grace = float(grace_seconds)
    if not math.isfinite(grace) or grace < 0.0:
        raise ValueError("grace_seconds must be finite and >= 0")

    psutil = _get_psutil()
    if psutil is None:
        return _win32_kill_process(
            pid,
            expected_ts,
            tree=tree,
            grace=grace,
            tol=tol,
        )

    try:
        proc = psutil.Process(pid)
        actual_ts = float(proc.create_time())
    except psutil.NoSuchProcess:
        return {
            "ok": False,
            "error": "process_not_found",
            "pid": pid,
            "expected_create_time": expected_ts,
        }
    except psutil.AccessDenied:
        return {
            "ok": False,
            "error": "access_denied",
            "pid": pid,
            "expected_create_time": expected_ts,
        }

    if abs(actual_ts - expected_ts) > tol:
        return {
            "ok": False,
            "error": "create_time_mismatch",
            "pid": pid,
            "expected_create_time": expected_ts,
            "actual_create_time": actual_ts,
            "tolerance_seconds": tol,
        }

    if tree:
        res = terminate_process_tree(pid, grace_seconds=grace)
        res["create_time"] = actual_ts
        return res

    terminated_pids: list[int] = []
    killed_pids: list[int] = []
    still_alive: list[Any] = []

    try:
        # Re-check create_time right before signalling to tighten the TOCTOU window.
        if abs(float(proc.create_time()) - expected_ts) > tol:
            return {
                "ok": False,
                "error": "create_time_mismatch",
                "pid": pid,
                "expected_create_time": expected_ts,
                "actual_create_time": float(proc.create_time()),
                "tolerance_seconds": tol,
            }
        if force:
            proc.kill()
            killed_pids.append(pid)
            _, still_alive = psutil.wait_procs([proc], timeout=min(max(grace, 0.2), 0.5))
        else:
            proc.terminate()
            terminated_pids.append(pid)
            _, still_alive = psutil.wait_procs([proc], timeout=grace)
            if still_alive and abs(float(proc.create_time()) - expected_ts) <= tol:
                proc.kill()
                killed_pids.append(pid)
                _, still_alive = psutil.wait_procs(
                    [proc], timeout=min(max(grace, 0.2), 0.5)
                )
    except psutil.NoSuchProcess:
        still_alive = []
    except psutil.AccessDenied:
        return {
            "ok": False,
            "error": "access_denied",
            "pid": pid,
            "create_time": actual_ts,
        }

    remaining_pids = [p.pid for p in still_alive]
    method = "psutil_kill" if force else "psutil_terminate"
    if not remaining_pids and not terminated_pids and not killed_pids:
        method = "already_exited"
    return {
        "ok": len(remaining_pids) == 0,
        "backend": "psutil",
        "pid": pid,
        "create_time": actual_ts,
        "method": method,
        "terminated_pids": terminated_pids,
        "killed_pids": killed_pids,
        "remaining_pids": remaining_pids,
        "remaining_processes": len(remaining_pids),
    }
