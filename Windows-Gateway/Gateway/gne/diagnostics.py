from __future__ import annotations

"""Lightweight, read-only host diagnostics for Gateway Native Execution.

This module intentionally has no third-party imports at module load. It is safe
to import from a lazy MCP surface and reports capabilities without changing
processes, jobs, services, environment variables, or system configuration.
"""
import importlib.util
import ctypes
import json
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Any


def _optional_module(name: str) -> dict[str, Any]:
    try:
        parts = name.split(".")
        for index in range(1, len(parts)):
            importlib.import_module(".".join(parts[:index]))
        spec = importlib.util.find_spec(name)
        return {"available": spec is not None, "origin": getattr(spec, "origin", None) if spec else None}
    except (ImportError, ValueError, ModuleNotFoundError) as exc:
        return {"available": False, "error": type(exc).__name__}


def probe_windows_capabilities() -> dict[str, Any]:
    """Report Win32 APIs and current Job Object membership; never creates a job."""
    result: dict[str, Any] = {"supported": os.name == "nt"}
    if os.name != "nt":
        return result
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        result["process_id"] = int(kernel32.GetCurrentProcessId())
        result["is_user_an_admin"] = bool(shell32.IsUserAnAdmin())
        is_in_job = kernel32.IsProcessInJob
        is_in_job.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        is_in_job.restype = wintypes.BOOL
        in_job = wintypes.BOOL(False)
        ok = bool(is_in_job(kernel32.GetCurrentProcess(), None, ctypes.byref(in_job)))
        result["current_process_in_job"] = bool(in_job.value) if ok else None
        result["job_membership_query_ok"] = ok
        result["create_pseudo_console"] = hasattr(kernel32, "CreatePseudoConsole")
        result["close_pseudo_console"] = hasattr(kernel32, "ClosePseudoConsole")
        result["initialize_proc_thread_attribute_list"] = hasattr(kernel32, "InitializeProcThreadAttributeList")
        result["create_process_w"] = hasattr(kernel32, "CreateProcessW")
        result["last_error"] = None if ok else int(ctypes.get_last_error())

        # Query the ambient job only when the current process is already in one.
        # JobObjectExtendedLimitInformation = 9; this is a read-only query.
        if ok and in_job.value:
            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_ulonglong) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount"
                )]

            class BASIC_LIMITS(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class EXTENDED_LIMITS(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", BASIC_LIMITS),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            query = kernel32.QueryInformationJobObject
            query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
            query.restype = wintypes.BOOL
            info = EXTENDED_LIMITS()
            queried = bool(query(None, 9, ctypes.byref(info), ctypes.sizeof(info), None))
            result["ambient_job_query_ok"] = queried
            if queried:
                result["ambient_job"] = {
                    "limit_flags": int(info.BasicLimitInformation.LimitFlags),
                    "active_process_limit": int(info.BasicLimitInformation.ActiveProcessLimit),
                    "process_memory_limit": int(info.ProcessMemoryLimit),
                    "job_memory_limit": int(info.JobMemoryLimit),
                }
            else:
                result["ambient_job_query_error"] = int(ctypes.get_last_error())
    except Exception as exc:
        result["probe_error"] = f"{type(exc).__name__}: {exc}"
    return result


def _win32_memory_status() -> dict[str, Any]:
    """Bounded Win32 GlobalMemoryStatusEx query without psutil/pywin32."""
    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32),
            ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    status = _MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
    kernel32.GlobalMemoryStatusEx.restype = ctypes.c_int
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise ctypes.WinError(ctypes.get_last_error())
    return {
        "memory_total_bytes": int(status.ullTotalPhys),
        "memory_available_bytes": int(status.ullAvailPhys),
        "memory_percent": float(status.dwMemoryLoad),
    }


def _win32_process_count(max_entries: int = 16384) -> int:
    """Bounded Win32 Toolhelp32 process count without psutil/pywin32."""
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = ctypes.c_int
    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (None, 0, INVALID_HANDLE_VALUE):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(entry)):
            return 0
        count = 1
        while count < max_entries and kernel32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(entry)):
            count += 1
        return count
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(snap))


def probe_resources(root: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"cpu_count": os.cpu_count()}
    try:
        import psutil  # optional and deliberately lazy
        vm = psutil.virtual_memory()
        result.update({
            "memory_total_bytes": int(vm.total),
            "memory_available_bytes": int(vm.available),
            "memory_percent": float(vm.percent),
        })
        result["process_count"] = len(psutil.pids())
    except Exception as exc:
        result["psutil_available"] = False
        result["psutil_error"] = type(exc).__name__
        if os.name == "nt":
            try:
                result.update(_win32_memory_status())
                result["process_count"] = _win32_process_count()
                result["resource_backend"] = "win32_ctypes"
            except Exception as win_exc:
                result["win32_resource_error"] = type(win_exc).__name__
    try:
        usage = shutil.disk_usage(Path(root or Path.cwd()))
        result.update({"disk_total_bytes": int(usage.total), "disk_free_bytes": int(usage.free)})
    except Exception as exc:
        result["disk_error"] = type(exc).__name__
    return result


def probe_host(root: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Return a JSON-serializable snapshot for startup diagnostics and P0."""
    try:
        from .search import resolve_rg_info
        ripgrep = resolve_rg_info()
    except Exception as exc:
        ripgrep = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "schema": "gne.host-capabilities.v1",
        "runtime": {
            "python_version": sys.version.split()[0],
            "python_executable": sys.executable,
            "implementation": platform.python_implementation(),
            "architecture": platform.architecture()[0],
            "platform": platform.platform(),
        },
        "windows": probe_windows_capabilities(),
        "resources": probe_resources(root),
        "dependencies": {
            name: _optional_module(name)
            for name in ("mcp", "mcp.server.fastmcp", "fastmcp", "psutil", "win32api", "win32job")
        },
        "binaries": {name: shutil.which(name) for name in ("powershell", "pwsh", "cmd", "ssh", "rg")},
        "ripgrep": ripgrep,
    }


def format_host_report(root: str | os.PathLike[str] | None = None) -> str:
    return json.dumps(probe_host(root), ensure_ascii=False, indent=2, sort_keys=True)
