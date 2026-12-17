"""Tests for native ctypes Win32 ConPTY and Pipe backends in Gateway/gne/conpty.py."""

import io
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

_GATEWAY_DIR = str(Path(__file__).resolve().parent.parent)
if _GATEWAY_DIR not in sys.path:
    sys.path.insert(0, _GATEWAY_DIR)

from gne import conpty, job_object, runtime  # noqa: E402

_PYTHON_EXE = getattr(sys, "_base_executable", sys.executable)


class ConPtyAndPipeTests(unittest.TestCase):
    def test_conpty_available_and_isolated_utf8_exit_drain(self) -> None:
        self.assertTrue(conpty.is_conpty_available())

        job, _ = job_object.create_session_job(kill_on_job_close=True)
        chunks: list[bytes] = []
        eof_event = threading.Event()
        lock = threading.Lock()

        def on_out(data: bytes) -> None:
            with lock:
                chunks.append(data)

        fake_stdout = io.StringIO()
        orig_stdout = sys.stdout
        sys.stdout = fake_stdout
        try:
            proc_obj = conpty.ConPtyProcess(
                _PYTHON_EXE,
                [
                    "-X",
                    "utf8",
                    "-c",
                    "import sys; print('CONPTY_AR_مرحبا_αβ', sys.stdout.isatty())",
                ],
                cols=90,
                rows=25,
                on_output=on_out,
                on_eof=eof_event.set,
                job=job,
            )
            self.addCleanup(lambda: proc_obj.close(terminate=True))
        finally:
            sys.stdout = orig_stdout

        self.assertTrue(proc_obj.resize(100, 30))
        code = proc_obj.wait_exit(5.0)
        self.assertEqual(code, 0)
        cleanup = proc_obj.close(terminate=False)
        self.assertTrue(cleanup["ok"])
        self.assertTrue(eof_event.wait(2.0))
        self.assertEqual(fake_stdout.getvalue(), "")

        # Idempotent close check.
        proc_obj.close(terminate=False)

        with lock:
            text = runtime.strip_ansi(b"".join(chunks).decode("utf-8", errors="replace"))
        self.assertIn("CONPTY_AR_مرحبا_αβ True", text)

    def test_conpty_interactive_and_forceful_close_no_deadlock(self) -> None:
        job, _ = job_object.create_session_job(kill_on_job_close=True)
        chunks: list[bytes] = []
        got_echo = threading.Event()
        eof_event = threading.Event()
        lock = threading.Lock()

        def on_out(data: bytes) -> None:
            with lock:
                chunks.append(data)
                joined = b"".join(chunks).decode("utf-8", errors="replace")
                if "ECHO_OK_مرحبا" in joined:
                    got_echo.set()

        proc_obj = conpty.ConPtyProcess(
            _PYTHON_EXE,
            [
                "-X",
                "utf8",
                "-c",
                "import sys, time; line=sys.stdin.readline().strip(); print('ECHO_OK_' + line, flush=True); time.sleep(20)",
            ],
            on_output=on_out,
            on_eof=eof_event.set,
            job=job,
        )
        self.addCleanup(lambda: proc_obj.close(terminate=True))

        proc_obj.write("مرحبا\r\n".encode("utf-8"))
        self.assertTrue(got_echo.wait(4.0))

        cleanup = proc_obj.close(terminate=True, grace_seconds=0.5)
        self.assertTrue(cleanup["ok"])
        self.assertTrue(eof_event.wait(2.0))

    def test_win32_pipe_process_interactive_separate_stderr(self) -> None:
        job, _ = job_object.create_session_job(kill_on_job_close=True)
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []
        out_eof = threading.Event()
        err_eof = threading.Event()
        lock = threading.Lock()

        def on_out(data: bytes) -> None:
            with lock:
                out_chunks.append(data)

        def on_err(data: bytes) -> None:
            with lock:
                err_chunks.append(data)

        proc_obj = conpty.Win32PipeProcess(
            _PYTHON_EXE,
            [
                "-X",
                "utf8",
                "-c",
                "import sys; line=sys.stdin.readline().strip(); "
                "sys.stdout.write('PIPE_OUT_' + line + ' ' + str(sys.stdout.isatty()) + '\\n'); "
                "sys.stderr.write('PIPE_ERR_' + line + '\\n')",
            ],
            on_output=on_out,
            on_eof=out_eof.set,
            on_stderr=on_err,
            on_stderr_eof=err_eof.set,
            job=job,
        )
        self.addCleanup(lambda: proc_obj.close(terminate=True))

        self.assertTrue(proc_obj.has_separate_stderr)
        self.assertFalse(proc_obj.resize(80, 24))
        proc_obj.write("مرحبا_αβ\n".encode("utf-8"))
        code = proc_obj.wait_exit(5.0)
        self.assertEqual(code, 0)
        proc_obj.close(terminate=False)
        self.assertTrue(out_eof.wait(2.0))
        self.assertTrue(err_eof.wait(2.0))

        with lock:
            out_text = b"".join(out_chunks).decode("utf-8", errors="replace")
            err_text = b"".join(err_chunks).decode("utf-8", errors="replace")
        self.assertIn("PIPE_OUT_مرحبا_αβ False", out_text)
        self.assertNotIn("PIPE_ERR_", out_text)
        self.assertIn("PIPE_ERR_مرحبا_αβ", err_text)
        self.assertNotIn("PIPE_OUT_", err_text)

    def test_concurrent_close_serializes_and_joins_drain_threads(self) -> None:
        job, _ = job_object.create_session_job(kill_on_job_close=True)
        eof_event = threading.Event()
        proc_obj = conpty.Win32PipeProcess(
            _PYTHON_EXE,
            ["-c", "import time; print('HI', flush=True); time.sleep(20)"],
            on_output=lambda _d: None,
            on_eof=eof_event.set,
            on_stderr=lambda _d: None,
            on_stderr_eof=lambda: None,
            job=job,
        )
        self.addCleanup(lambda: proc_obj.close(terminate=True))

        barrier = threading.Barrier(2)
        results: list[tuple[dict, bool, bool, bool]] = []
        res_lock = threading.Lock()

        def worker() -> None:
            barrier.wait(timeout=3.0)
            rep = proc_obj.close(terminate=True, grace_seconds=0.5)
            out_alive = bool(proc_obj._drain_thread and proc_obj._drain_thread.is_alive())
            err_alive = bool(
                proc_obj._stderr_drain_thread and proc_obj._stderr_drain_thread.is_alive()
            )
            closed_ok = proc_obj._closed and proc_obj._h_process is None
            with res_lock:
                results.append((rep, out_alive, err_alive, closed_ok))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=6.0)
        t2.join(timeout=6.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(len(results), 2)
        for rep, out_alive, err_alive, closed_ok in results:
            self.assertTrue(rep["ok"])
            self.assertFalse(out_alive)
            self.assertFalse(err_alive)
            self.assertTrue(closed_ok)
        self.assertTrue(eof_event.is_set())

    def test_win32_pipe_batch_cmd_with_spaces_and_quoted_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spaced_dir = Path(tmp) / "dir with spaces"
            spaced_dir.mkdir(parents=True, exist_ok=True)
            script = spaced_dir / "echo args.cmd"
            script.write_text(
                '@echo off\r\necho ARG1="%~1"\r\necho ARG2="%~2"\r\n',
                encoding="utf-8",
            )

            chunks: list[bytes] = []
            eof_event = threading.Event()
            proc_obj = conpty.Win32PipeProcess(
                str(script),
                ["arg with spaces", "a&b"],
                cwd=str(spaced_dir),
                on_output=chunks.append,
                on_eof=eof_event.set,
            )
            self.addCleanup(lambda: proc_obj.close(terminate=True))
            self.assertTrue(proc_obj.wrapped_via_cmd)
            code = proc_obj.wait_exit(5.0)
            self.assertEqual(code, 0)
            proc_obj.close(terminate=False)
            self.assertTrue(eof_event.wait(2.0))
            out = b"".join(chunks).decode("utf-8", errors="replace")
            self.assertIn('ARG1="arg with spaces"', out)
            self.assertIn('ARG2="a&b"', out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
