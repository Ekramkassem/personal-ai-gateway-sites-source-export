"""Native ctypes Windows ConPTY and Win32 Pipe process backends for GNE.

Key Win32 invariants verified on this host:
- Explicit argtypes/restype on every kernel32 call (no 64-bit handle truncation).
- ConPTY passes STARTF_USESTDHANDLES with NULL std handles so children get pty stdio
  (isatty() == True) without inheriting/leaking onto parent MCP stdio pipes, and never
  passes CREATE_NEW_CONSOLE or CREATE_NO_WINDOW.
- UpdateProcThreadAttribute receives HPCON handle directly for PSEUDOCONSOLE and a
  unique handle array for HANDLE_LIST.
- Processes spawn with CREATE_SUSPENDED, assign to JobObject before ResumeThread, and
  fall back gracefully if nested job assignment fails.
- ClosePseudoConsole runs while the async output drain thread actively reads out_r so
  buffered ConPTY output flushes without deadlocking.
- Zero import side effects; no shell=True; no pywinpty; no privilege gates or path jails.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import threading
import time
from typing import Any, Callable, Mapping, Sequence

if __package__:
    from . import job_object, runtime
else:
    import job_object  # type: ignore[no-redef]
    import runtime  # type: ignore[no-redef]

HANDLE_FLAG_INHERIT = 0x00000001
STARTF_USESTDHANDLES = 0x00000100

CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_NO_WINDOW = 0x08000000

PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF
STILL_ACTIVE = 259


class COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


_k32_lock = threading.Lock()
_k32_dll: Any = None


def _kernel32() -> Any:
    global _k32_dll
    if _k32_dll is not None:
        return _k32_dll
    with _k32_lock:
        if _k32_dll is not None:
            return _k32_dll
        if os.name != "nt":
            raise OSError("Win32 ConPTY/Pipe APIs are only available on Windows")
        dll = ctypes.WinDLL("kernel32", use_last_error=True)

        dll.CreatePipe.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            ctypes.POINTER(wintypes.HANDLE),
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dll.CreatePipe.restype = wintypes.BOOL

        dll.SetHandleInformation.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        dll.SetHandleInformation.restype = wintypes.BOOL

        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        dll.CloseHandle.restype = wintypes.BOOL

        dll.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        dll.ReadFile.restype = wintypes.BOOL

        dll.WriteFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        dll.WriteFile.restype = wintypes.BOOL

        dll.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        dll.CancelIoEx.restype = wintypes.BOOL

        dll.InitializeProcThreadAttributeList.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        dll.InitializeProcThreadAttributeList.restype = wintypes.BOOL

        dll.UpdateProcThreadAttribute.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        dll.UpdateProcThreadAttribute.restype = wintypes.BOOL

        dll.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        dll.DeleteProcThreadAttributeList.restype = None

        dll.CreateProcessW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(STARTUPINFOEXW),
            ctypes.POINTER(PROCESS_INFORMATION),
        ]
        dll.CreateProcessW.restype = wintypes.BOOL

        dll.ResumeThread.argtypes = [wintypes.HANDLE]
        dll.ResumeThread.restype = wintypes.DWORD

        dll.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        dll.TerminateProcess.restype = wintypes.BOOL

        dll.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        dll.WaitForSingleObject.restype = wintypes.DWORD

        dll.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        dll.GetExitCodeProcess.restype = wintypes.BOOL

        if hasattr(dll, "CreatePseudoConsole"):
            dll.CreatePseudoConsole.argtypes = [
                COORD,
                wintypes.HANDLE,
                wintypes.HANDLE,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.HANDLE),
            ]
            dll.CreatePseudoConsole.restype = ctypes.c_long

        if hasattr(dll, "ClosePseudoConsole"):
            dll.ClosePseudoConsole.argtypes = [wintypes.HANDLE]
            dll.ClosePseudoConsole.restype = None

        if hasattr(dll, "ResizePseudoConsole"):
            dll.ResizePseudoConsole.argtypes = [wintypes.HANDLE, COORD]
            dll.ResizePseudoConsole.restype = ctypes.c_long

        _k32_dll = dll
        return _k32_dll


def is_conpty_available() -> bool:
    """Return True if the host OS exports Win32 ConPTY and proc-thread attribute APIs."""
    if os.name != "nt":
        return False
    try:
        dll = _kernel32()
    except OSError:
        return False
    required = (
        "CreatePseudoConsole",
        "ClosePseudoConsole",
        "ResizePseudoConsole",
        "InitializeProcThreadAttributeList",
        "UpdateProcThreadAttribute",
        "DeleteProcThreadAttributeList",
    )
    return all(hasattr(dll, name) for name in required)


def _close_handle_safe(h: int | None) -> None:
    if h:
        try:
            _kernel32().CloseHandle(wintypes.HANDLE(h))
        except Exception:
            pass


def _create_pipe_pair() -> tuple[int, int]:
    k32 = _kernel32()
    r = wintypes.HANDLE()
    w = wintypes.HANDLE()
    if not k32.CreatePipe(ctypes.byref(r), ctypes.byref(w), None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(r.value), int(w.value)


def _build_attr_list(attribute: int, value_ptr: Any, value_size: int) -> ctypes.Array[ctypes.c_char]:
    k32 = _kernel32()
    size = ctypes.c_size_t(0)
    k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
    if size.value == 0:
        raise ctypes.WinError(ctypes.get_last_error())
    buf = ctypes.create_string_buffer(size.value)
    if not k32.InitializeProcThreadAttributeList(buf, 1, 0, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not k32.UpdateProcThreadAttribute(
            buf,
            0,
            attribute,
            value_ptr,
            value_size,
            None,
            None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
    except Exception:
        k32.DeleteProcThreadAttributeList(buf)
        raise
    return buf


class _BaseWin32Process:
    """Shared lifecycle, suspended Job assignment, async drain, and I/O helpers."""

    mode: str = "pipe"
    has_separate_stderr: bool = False

    def __init__(
        self,
        *,
        on_output: Callable[[bytes], None],
        on_eof: Callable[[], None] | None = None,
        on_stderr: Callable[[bytes], None] | None = None,
        on_stderr_eof: Callable[[], None] | None = None,
        job: job_object.JobObject | None = None,
    ) -> None:
        self._on_output = on_output
        self._on_eof = on_eof
        self._on_stderr = on_stderr if on_stderr is not None else on_output
        self._on_stderr_eof = on_stderr_eof
        self._job = job
        self._lock = threading.Lock()
        self._proc_wait_cond = threading.Condition(self._lock)
        self._active_proc_waits = 0
        self._write_lock = threading.Lock()
        self._drain_stop = threading.Event()
        self._close_done = threading.Event()
        self._eof_emitted = False
        self._stderr_eof_emitted = False

        self.pid: int = 0
        self.created_at_epoch: float = 0.0
        self.wrapped_via_cmd: bool = False
        self._h_process: int | None = None
        self._in_w: int | None = None
        self._out_r: int | None = None
        self._err_r: int | None = None
        self._hpc: int | None = None
        self._drain_thread: threading.Thread | None = None
        self._stderr_drain_thread: threading.Thread | None = None
        self._close_started = False
        self._closed = False
        self._exit_code: int | None = None
        self.job_assigned: bool = False
        self.job_assign_error: int | None = None
        self._cleanup_report: dict[str, Any] | None = None

    def _emit_eof(self) -> None:
        cb: Callable[[], None] | None = None
        with self._lock:
            if not self._eof_emitted:
                self._eof_emitted = True
                cb = self._on_eof
        if cb is not None:
            cb()

    def _emit_stderr_eof(self) -> None:
        cb: Callable[[], None] | None = None
        with self._lock:
            if not self._stderr_eof_emitted:
                self._stderr_eof_emitted = True
                cb = self._on_stderr_eof
        if cb is not None:
            cb()

    def _drain_loop(self) -> None:
        k32 = _kernel32()
        rbuf = ctypes.create_string_buffer(4096)
        nread = wintypes.DWORD(0)
        try:
            while not self._drain_stop.is_set():
                with self._lock:
                    handle = self._out_r
                if not handle:
                    break
                ok = k32.ReadFile(
                    wintypes.HANDLE(handle),
                    rbuf,
                    4096,
                    ctypes.byref(nread),
                    None,
                )
                if not ok or nread.value == 0:
                    break
                chunk = rbuf.raw[: nread.value]
                self._on_output(chunk)
        finally:
            self._emit_eof()

    def _stderr_drain_loop(self) -> None:
        k32 = _kernel32()
        rbuf = ctypes.create_string_buffer(4096)
        nread = wintypes.DWORD(0)
        try:
            while not self._drain_stop.is_set():
                with self._lock:
                    handle = self._err_r
                if not handle:
                    break
                ok = k32.ReadFile(
                    wintypes.HANDLE(handle),
                    rbuf,
                    4096,
                    ctypes.byref(nread),
                    None,
                )
                if not ok or nread.value == 0:
                    break
                chunk = rbuf.raw[: nread.value]
                self._on_stderr(chunk)
        finally:
            self._emit_stderr_eof()

    def _finish_launch(self, pi: PROCESS_INFORMATION) -> None:
        k32 = _kernel32()
        self.pid = int(pi.dwProcessId)
        self._h_process = int(pi.hProcess)
        h_thread = int(pi.hThread)

        try:
            if self._job is not None and not self._job.closed:
                assigned, err = self._job.assign_process_handle(
                    self._h_process,
                    pid=self.pid,
                )
                self.job_assigned = assigned
                self.job_assign_error = None if assigned else err

            self._drain_thread = threading.Thread(
                target=self._drain_loop,
                name=f"gne-{self.mode}-drain-{self.pid}",
                daemon=True,
            )
            self._drain_thread.start()

            if self._err_r:
                self._stderr_drain_thread = threading.Thread(
                    target=self._stderr_drain_loop,
                    name=f"gne-{self.mode}-err-{self.pid}",
                    daemon=True,
                )
                self._stderr_drain_thread.start()

            if k32.ResumeThread(wintypes.HANDLE(h_thread)) == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception:
            self.close(terminate=True)
            raise
        finally:
            _close_handle_safe(h_thread)

    def write(self, data: bytes) -> int:
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("data must be bytes")
        payload = bytes(data)
        if not payload:
            return 0
        with self._write_lock:
            with self._lock:
                handle = self._in_w
                closing = self._close_started or self._closed
            if closing or not handle:
                raise OSError("Process stdin handle is closed")
            k32 = _kernel32()
            total = 0
            view = memoryview(payload)
            while total < len(payload):
                chunk = view[total:]
                written = wintypes.DWORD(0)
                buf = (ctypes.c_byte * len(chunk)).from_buffer_copy(chunk)
                ok = k32.WriteFile(
                    wintypes.HANDLE(handle),
                    buf,
                    len(chunk),
                    ctypes.byref(written),
                    None,
                )
                if not ok:
                    raise ctypes.WinError(ctypes.get_last_error())
                if written.value == 0:
                    break
                total += int(written.value)
            return total

    def resize(self, cols: int, rows: int) -> bool:
        return False

    def poll_exit(self) -> int | None:
        with self._lock:
            if self._exit_code is not None:
                return self._exit_code
            if self._closed or not self._h_process:
                return self._exit_code
            h_proc = self._h_process
            self._active_proc_waits += 1
        try:
            k32 = _kernel32()
            wait_res = k32.WaitForSingleObject(wintypes.HANDLE(h_proc), 0)
            if wait_res != WAIT_OBJECT_0:
                return None
            code = wintypes.DWORD(0)
            if k32.GetExitCodeProcess(wintypes.HANDLE(h_proc), ctypes.byref(code)):
                if code.value != STILL_ACTIVE:
                    with self._lock:
                        self._exit_code = int(code.value)
                    return int(code.value)
            return None
        finally:
            with self._proc_wait_cond:
                self._active_proc_waits -= 1
                if self._active_proc_waits == 0:
                    self._proc_wait_cond.notify_all()

    def wait_exit(self, timeout_seconds: float | None = None) -> int | None:
        with self._lock:
            if self._exit_code is not None:
                return self._exit_code
            if self._closed or not self._h_process:
                return self._exit_code
            h_proc = self._h_process
            self._active_proc_waits += 1
        try:
            timeout_ms = (
                INFINITE
                if timeout_seconds is None
                else max(0, int(timeout_seconds * 1000))
            )
            k32 = _kernel32()
            wait_res = k32.WaitForSingleObject(wintypes.HANDLE(h_proc), timeout_ms)
            if wait_res != WAIT_OBJECT_0:
                return None
            code = wintypes.DWORD(0)
            if k32.GetExitCodeProcess(wintypes.HANDLE(h_proc), ctypes.byref(code)):
                if code.value != STILL_ACTIVE:
                    with self._lock:
                        self._exit_code = int(code.value)
                    return int(code.value)
            return None
        finally:
            with self._proc_wait_cond:
                self._active_proc_waits -= 1
                if self._active_proc_waits == 0:
                    self._proc_wait_cond.notify_all()

    def _finish_drain_thread(
        self,
        thread: threading.Thread | None,
        attr_name: str,
        deadline: float,
    ) -> bool:
        k32 = _kernel32()
        if thread is not None and thread.is_alive():
            remaining = max(0.05, deadline - time.monotonic())
            thread.join(timeout=remaining)

        with self._lock:
            handle = getattr(self, attr_name)

        if thread is not None and thread.is_alive():
            self._drain_stop.set()
            for _ in range(4):
                if handle:
                    try:
                        k32.CancelIoEx(wintypes.HANDLE(handle), None)
                    except Exception:
                        pass
                thread.join(timeout=0.25)
                if not thread.is_alive():
                    break

        if thread is not None and thread.is_alive():
            # Never close a pipe handle while ReadFile still owns it (prevents handle reuse).
            return False

        with self._lock:
            handle = getattr(self, attr_name)
            setattr(self, attr_name, None)
        _close_handle_safe(handle)
        return True

    def close(self, *, terminate: bool = False, grace_seconds: float = 0.5) -> dict[str, Any]:
        with self._lock:
            if self._close_started:
                wait_only = True
            else:
                self._close_started = True
                wait_only = False
                h_proc = self._h_process
                hpc = self._hpc
                self._hpc = None
                drain_thread = self._drain_thread
                stderr_drain_thread = self._stderr_drain_thread
                pid = self.pid
                created_epoch = self.created_at_epoch
                job = self._job
                job_assigned = self.job_assigned

        if wait_only:
            self._close_done.wait()
            with self._lock:
                return dict(self._cleanup_report or {"ok": True, "already_closed": True})

        k32 = _kernel32()
        cleanup: dict[str, Any] = {
            "ok": True,
            "method": "natural_exit",
            "terminated": False,
            "remaining_processes": 0,
            "job_closed": False,
        }
        try:
            if terminate:
                cleanup = job_object.cleanup_job_and_process(
                    pid if pid > 0 else None,
                    job,
                    process_handle=h_proc,
                    grace_seconds=grace_seconds,
                    job_assigned=job_assigned,
                    min_create_time=max(0.0, created_epoch - 1.0) if created_epoch else None,
                )

            # Synchronize with any concurrent write() before closing stdin handle.
            with self._write_lock:
                with self._lock:
                    in_w = self._in_w
                    self._in_w = None
            _close_handle_safe(in_w)

            # ClosePseudoConsole AFTER stdin EOF and WHILE drain_thread actively reads out_r.
            if hpc:
                try:
                    k32.ClosePseudoConsole(wintypes.HANDLE(hpc))
                except Exception:
                    pass

            join_deadline = time.monotonic() + 2.0
            out_ok = self._finish_drain_thread(drain_thread, "_out_r", join_deadline)
            err_ok = self._finish_drain_thread(stderr_drain_thread, "_err_r", join_deadline)
            if not (out_ok and err_ok):
                cleanup["drain_timeout"] = True

            # Wait for any concurrent wait_exit()/poll_exit() callers before closing h_process.
            proc_deadline = time.monotonic() + 1.0
            with self._proc_wait_cond:
                while self._active_proc_waits > 0:
                    rem = proc_deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self._proc_wait_cond.wait(timeout=rem)

            with self._lock:
                can_close_proc = self._active_proc_waits == 0
                h_proc_cur = self._h_process if can_close_proc else None
                if can_close_proc:
                    self._h_process = None
                cur_exit = self._exit_code

            if cur_exit is None and h_proc_cur:
                wait_res = k32.WaitForSingleObject(wintypes.HANDLE(h_proc_cur), 500)
                if wait_res == WAIT_OBJECT_0:
                    code = wintypes.DWORD(0)
                    if k32.GetExitCodeProcess(wintypes.HANDLE(h_proc_cur), ctypes.byref(code)):
                        if code.value != STILL_ACTIVE:
                            with self._lock:
                                self._exit_code = int(code.value)
            _close_handle_safe(h_proc_cur)

            if job is not None and not job.closed:
                job.close()
                cleanup["job_closed"] = True

            self._emit_eof()
            if self._on_stderr_eof is not None:
                self._emit_stderr_eof()
            with self._lock:
                self._cleanup_report = dict(cleanup)
            return cleanup
        finally:
            with self._lock:
                self._closed = True
            self._close_done.set()


class ConPtyProcess(_BaseWin32Process):
    """Process attached to a native Win32 ConPTY pseudo-console."""

    mode = "pty"

    def __init__(
        self,
        executable: str,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        cols: int = 120,
        rows: int = 30,
        on_output: Callable[[bytes], None],
        on_eof: Callable[[], None] | None = None,
        job: job_object.JobObject | None = None,
    ) -> None:
        if not is_conpty_available():
            raise RuntimeError("Windows ConPTY API is not available on this host")
        if isinstance(cols, bool) or not isinstance(cols, int) or cols < 1:
            raise ValueError("cols must be an int >= 1")
        if isinstance(rows, bool) or not isinstance(rows, int) or rows < 1:
            raise ValueError("rows must be an int >= 1")

        super().__init__(on_output=on_output, on_eof=on_eof, job=job)
        k32 = _kernel32()

        in_r, in_w = _create_pipe_pair()
        out_r, out_w = _create_pipe_pair()
        hpc = wintypes.HANDLE()
        attr_buf = None
        started = False

        try:
            hr = k32.CreatePseudoConsole(
                COORD(cols, rows),
                wintypes.HANDLE(in_r),
                wintypes.HANDLE(out_w),
                0,
                ctypes.byref(hpc),
            )
            if hr != 0:
                raise ctypes.WinError(hr & 0xFFFFFFFF if hr < 0 else hr)

            # ConPTY duplicates/owns its internal endpoints; close ours immediately so EOF works.
            _close_handle_safe(in_r)
            in_r = 0
            _close_handle_safe(out_w)
            out_w = 0

            # Pass HPCON handle directly (NOT byref(hpc)) per Win32 API contract.
            attr_buf = _build_attr_list(
                PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                hpc,
                ctypes.sizeof(wintypes.HANDLE),
            )

            si = STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
            # STARTF_USESTDHANDLES with NULL handles isolates child stdio from parent MCP pipes.
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            si.lpAttributeList = ctypes.addressof(attr_buf)

            child_env = env if env is not None else runtime.build_child_environment()
            env_bytes = runtime.encode_windows_env_block(child_env)
            ebuf = ctypes.create_string_buffer(env_bytes, len(env_bytes))
            app_name, cmdline, wrapped = runtime.prepare_launch_command(
                executable, argv, child_env
            )
            cbuf = ctypes.create_unicode_buffer(cmdline)
            self.wrapped_via_cmd = wrapped
            self.created_at_epoch = time.time()

            pi = PROCESS_INFORMATION()
            flags = (
                EXTENDED_STARTUPINFO_PRESENT
                | CREATE_SUSPENDED
                | CREATE_UNICODE_ENVIRONMENT
            )
            ok = k32.CreateProcessW(
                app_name,
                cbuf,
                None,
                None,
                False,
                flags,
                ebuf,
                cwd,
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())

            self._in_w = in_w
            self._out_r = out_r
            self._hpc = int(hpc.value)
            started = True
            self._finish_launch(pi)
        finally:
            if attr_buf is not None:
                k32.DeleteProcThreadAttributeList(attr_buf)
            _close_handle_safe(in_r)
            _close_handle_safe(out_w)
            if not started:
                if hpc.value:
                    try:
                        k32.ClosePseudoConsole(hpc)
                    except Exception:
                        pass
                _close_handle_safe(in_w)
                _close_handle_safe(out_r)

    def resize(self, cols: int, rows: int) -> bool:
        if isinstance(cols, bool) or not isinstance(cols, int) or cols < 1:
            raise ValueError("cols must be an int >= 1")
        if isinstance(rows, bool) or not isinstance(rows, int) or rows < 1:
            raise ValueError("rows must be an int >= 1")
        with self._lock:
            hpc = self._hpc
            closing = self._close_started or self._closed
        if closing or not hpc:
            return False
        hr = _kernel32().ResizePseudoConsole(wintypes.HANDLE(hpc), COORD(cols, rows))
        return hr == 0


class Win32PipeProcess(_BaseWin32Process):
    """Windowless Win32 pipe process with distinct stdout & stderr pipes via HANDLE_LIST."""

    mode = "pipe"
    has_separate_stderr = True

    def __init__(
        self,
        executable: str,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        on_output: Callable[[bytes], None],
        on_eof: Callable[[], None] | None = None,
        on_stderr: Callable[[bytes], None] | None = None,
        on_stderr_eof: Callable[[], None] | None = None,
        job: job_object.JobObject | None = None,
    ) -> None:
        super().__init__(
            on_output=on_output,
            on_eof=on_eof,
            on_stderr=on_stderr,
            on_stderr_eof=on_stderr_eof,
            job=job,
        )
        k32 = _kernel32()

        in_r, in_w = _create_pipe_pair()
        out_r, out_w = _create_pipe_pair()
        err_r, err_w = _create_pipe_pair()
        attr_buf = None
        started = False

        try:
            for h in (in_r, out_w, err_w):
                if not k32.SetHandleInformation(
                    wintypes.HANDLE(h), HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT
                ):
                    raise ctypes.WinError(ctypes.get_last_error())

            # Unique handle list: distinct stdin, stdout, and stderr handles.
            handle_list = (wintypes.HANDLE * 3)(in_r, out_w, err_w)
            attr_buf = _build_attr_list(
                PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                handle_list,
                ctypes.sizeof(handle_list),
            )

            si = STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            si.StartupInfo.hStdInput = wintypes.HANDLE(in_r)
            si.StartupInfo.hStdOutput = wintypes.HANDLE(out_w)
            si.StartupInfo.hStdError = wintypes.HANDLE(err_w)
            si.lpAttributeList = ctypes.addressof(attr_buf)

            child_env = env if env is not None else runtime.build_child_environment()
            env_bytes = runtime.encode_windows_env_block(child_env)
            ebuf = ctypes.create_string_buffer(env_bytes, len(env_bytes))
            app_name, cmdline, wrapped = runtime.prepare_launch_command(
                executable, argv, child_env
            )
            cbuf = ctypes.create_unicode_buffer(cmdline)
            self.wrapped_via_cmd = wrapped
            self.created_at_epoch = time.time()

            pi = PROCESS_INFORMATION()
            flags = (
                EXTENDED_STARTUPINFO_PRESENT
                | CREATE_SUSPENDED
                | CREATE_NO_WINDOW
                | CREATE_UNICODE_ENVIRONMENT
            )
            ok = k32.CreateProcessW(
                app_name,
                cbuf,
                None,
                None,
                True,
                flags,
                ebuf,
                cwd,
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())

            _close_handle_safe(in_r)
            in_r = 0
            _close_handle_safe(out_w)
            out_w = 0
            _close_handle_safe(err_w)
            err_w = 0

            self._in_w = in_w
            self._out_r = out_r
            self._err_r = err_r
            started = True
            self._finish_launch(pi)
        finally:
            if attr_buf is not None:
                k32.DeleteProcThreadAttributeList(attr_buf)
            _close_handle_safe(in_r)
            _close_handle_safe(out_w)
            _close_handle_safe(err_w)
            if not started:
                _close_handle_safe(in_w)
                _close_handle_safe(out_r)
                _close_handle_safe(err_r)
