"""Integration and contract tests for Gateway/gne/terminal.py."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest

_GATEWAY_DIR = str(Path(__file__).resolve().parent.parent)
if _GATEWAY_DIR not in sys.path:
    sys.path.insert(0, _GATEWAY_DIR)

from gne import proc, runtime, terminal  # noqa: E402

_PYTHON_EXE = Path(getattr(sys, "_base_executable", sys.executable))


class TerminalTests(unittest.TestCase):
    def tearDown(self) -> None:
        terminal.shutdown_all_sessions(grace_seconds=0.3)

    def test_no_gateway_imports_and_lazy_sessions(self) -> None:
        loaded_gateways = [
            name for name in sys.modules if name.startswith("gateway_v") or name == "workflow"
        ]
        self.assertEqual(loaded_gateways, [])
        listed = terminal.list_sessions()
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["count"], 0)
        json.dumps(listed)

    def test_pipe_default_separate_streams_and_utf8_pagination(self) -> None:
        # Omit -X utf8 to verify PYTHONUTF8=1 / PYTHONIOENCODING=utf-8 child defaults.
        clean_env = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        res = terminal.start_process(
            _PYTHON_EXE,
            [
                "-c",
                "import sys; sys.stdout.write('مرحبا_αβ_🚀'); sys.stderr.write('ERR_مرحبا_αβ')",
            ],
            cwd=Path(_GATEWAY_DIR),
            wait_initial_ms=1000,
            ring_buffer_bytes=runtime.MIN_RING_BYTES,
        )
        sid = res["session_id"]
        self.addCleanup(lambda: terminal.terminate_session(sid, remove=True))
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "pipe")
        self.assertTrue(res["separate_stderr"])
        self.assertIsNone(res["timeout_seconds"])
        # Confirm python UTF-8 defaults applied unless already present in parent env.
        if "PYTHONUTF8" not in os.environ and "PYTHONIOENCODING" not in os.environ:
            self.assertTrue(res["python_utf8_defaults_applied"])
        self.assertEqual(res["stdout"], "مرحبا_αβ_🚀")
        self.assertEqual(res["stderr"], "ERR_مرحبا_αβ")
        self.assertIn("مرحبا_αβ_🚀", res["output"])
        self.assertIn("ERR_مرحبا_αβ", res["output"])
        json.dumps(res)

        listed = terminal.list_sessions()
        self.assertGreaterEqual(listed["count"], 1)
        self.assertEqual(listed["sessions"][-1]["separate_stderr"], True)

        # Independent stdout pagination splitting multi-byte UTF-8 chars.
        out_parts = []
        cursor = 0
        while True:
            page = terminal.read_process_output(
                sid, cursor=cursor, max_bytes=5, stream="stdout", wait_ms=100
            )
            self.assertTrue(page["ok"])
            self.assertEqual(page["stream"], "stdout")
            out_parts.append(page["output"])
            cursor = page["next_cursor"]
            json.dumps(page)
            if not page["has_more"] and page["eof"]:
                break
        self.assertEqual("".join(out_parts), "مرحبا_αβ_🚀")
        self.assertNotIn("\ufffd", "".join(out_parts))

        # Independent stderr pagination splitting multi-byte UTF-8 chars.
        err_parts = []
        ecur = 0
        while True:
            epage = terminal.read_process_output(
                sid, cursor=ecur, max_bytes=5, stream="stderr", wait_ms=100
            )
            self.assertTrue(epage["ok"])
            self.assertEqual(epage["stream"], "stderr")
            err_parts.append(epage["output"])
            ecur = epage["next_cursor"]
            json.dumps(epage)
            if not epage["has_more"] and epage["eof"]:
                break
        self.assertEqual("".join(err_parts), "ERR_مرحبا_αβ")
        self.assertNotIn("\ufffd", "".join(err_parts))

        # Combined call with explicit independent cursors works seamlessly.
        comb = terminal.read_process_output(
            sid, cursor=0, stream="combined", stdout_cursor=0, stderr_cursor=0
        )
        self.assertEqual(comb["stdout"], "مرحبا_αβ_🚀")
        self.assertEqual(comb["stderr"], "ERR_مرحبا_αβ")

        with self.assertRaises(ValueError):
            terminal.read_process_output(sid, stream="invalid")

        term = terminal.terminate_session(sid, remove=True)
        self.assertTrue(term["ok"])
        json.dumps(term)
        del clean_env

    def test_pty_opt_in_interactive_session(self) -> None:
        started = terminal.start_process(
            _PYTHON_EXE,
            ["-X", "utf8", "-q", "-i"],
            mode="pty",
            timeout_seconds=15,
            wait_initial_ms=800,
            ring_buffer_bytes=8192,
        )
        sid = started["session_id"]
        self.addCleanup(lambda: terminal.terminate_session(sid, remove=True))
        self.assertTrue(started["ok"])
        self.assertEqual(started["mode"], "pty")

        resized = terminal.resize_session(sid, 110, 32)
        self.assertTrue(resized["ok"])

        inter = terminal.interact_with_process(
            sid,
            "print('PTY_AR_مرحبا_αβ')\n",
            wait_ms=1000,
        )
        self.assertTrue(inter["ok"])
        clean_out = runtime.strip_ansi(inter["output"])
        if "PTY_AR_مرحبا_αβ" not in clean_out:
            more = terminal.read_process_output(sid, cursor=inter["next_cursor"], wait_ms=800)
            clean_out += runtime.strip_ansi(more["output"])
        self.assertIn("PTY_AR_مرحبا_αβ", clean_out)
        json.dumps(inter)

        pid = started["pid"]
        term = terminal.terminate_session(sid, remove=True)
        self.assertTrue(term["ok"])
        self.assertFalse(proc.get_process_info(pid)["ok"])

    def test_powershell_51_arabic_greek_utf8_and_env_preservation(self) -> None:
        ps_cmd = (
            "Write-Output ('PS51_' + 'مرحبا_العالم' + '_αβ_' + "
            "[bool]$env:PATHEXT + '_' + [bool]$env:ProgramData + '_' + [bool]$env:PSModulePath)\n"
        )
        started = terminal.start_process(
            "powershell.exe",
            ["-NoLogo", "-NoProfile"],
            mode="pipe",
            timeout_seconds=20,
            wait_initial_ms=2500,
            ring_buffer_bytes=16384,
        )
        sid = started["session_id"]
        self.addCleanup(lambda: terminal.terminate_session(sid, remove=True))
        self.assertTrue(started["ok"])
        self.assertTrue(started["powershell_utf8_bootstrapped"])

        # Wait briefly for PowerShell prompt if initial banner took slightly > 2.5s under load.
        buf = started["output"]
        cursor = started["next_cursor"]
        deadline = time.monotonic() + 3.0
        while not runtime.detect_repl_prompt(buf)["detected"] and time.monotonic() < deadline:
            more = terminal.read_process_output(sid, cursor=cursor, wait_ms=250)
            buf += more["output"]
            cursor = more["next_cursor"]

        inter = terminal.interact_with_process(sid, ps_cmd, wait_ms=2000)
        self.assertTrue(inter["ok"])
        out = inter["output"]
        cursor = inter["next_cursor"]
        deadline = time.monotonic() + 3.0
        while "PS51_مرحبا_العالم_αβ_True_True_True" not in out and time.monotonic() < deadline:
            more = terminal.read_process_output(sid, cursor=cursor, wait_ms=250)
            out += more["output"]
            cursor = more["next_cursor"]

        self.assertIn("PS51_مرحبا_العالم_αβ_True_True_True", out)
        term = terminal.terminate_session(sid, remove=True)
        self.assertTrue(term["ok"])

    def test_inactivity_timeout_and_error_semantics(self) -> None:
        with self.assertRaises(TypeError):
            terminal.start_process(_PYTHON_EXE, "-c print(1)")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            terminal.start_process(_PYTHON_EXE, ["-c", "print(1)"], mode="invalid")

        missing_read = terminal.read_process_output("missing-session")
        self.assertFalse(missing_read["ok"])
        self.assertEqual(missing_read["error"], "session_not_found")
        missing_inter = terminal.interact_with_process("missing-session", "hi\n")
        self.assertFalse(missing_inter["ok"])
        self.assertEqual(missing_inter["error"], "session_not_found")
        missing_term = terminal.terminate_session("missing-session")
        self.assertFalse(missing_term["ok"])
        self.assertEqual(missing_term["error"], "session_not_found")

        started = terminal.start_process(
            _PYTHON_EXE,
            ["-c", "import time; time.sleep(20)"],
            timeout_seconds=0.4,
            wait_initial_ms=100,
            ring_buffer_bytes=runtime.MIN_RING_BYTES,
        )
        sid = started["session_id"]
        pid = started["pid"]
        self.addCleanup(lambda: terminal.terminate_session(sid, remove=True))

        deadline = time.monotonic() + 3.0
        status = started["status"]
        while status == "running" and time.monotonic() < deadline:
            status = terminal.read_process_output(sid, cursor=0)["status"]
            if status == "running":
                time.sleep(0.05)

        self.assertEqual(status, "timed_out")
        self.assertFalse(proc.get_process_info(pid)["ok"])

    def test_fast_exit_flushes_output_before_exited_status(self) -> None:
        for mode in ("pipe", "pty"):
            started = terminal.start_process(
                _PYTHON_EXE,
                [
                    "-c",
                    "import sys; print('FAST_FLUSH_مرحبا_αβ_' + sys.argv[1], flush=True)",
                    mode,
                ],
                mode=mode,
                wait_initial_ms=2500,
                ring_buffer_bytes=8192,
            )
            sid = started["session_id"]
            self.addCleanup(lambda s=sid: terminal.terminate_session(s, remove=True))
            self.assertTrue(started["ok"])
            self.assertEqual(started["status"], "exited")
            self.assertEqual(started["exit_code"], 0)
            clean = runtime.strip_ansi(started["output"])
            self.assertIn(f"FAST_FLUSH_مرحبا_αβ_{mode}", clean)
            read_back = terminal.read_process_output(sid, cursor=0)
            self.assertTrue(read_back["eof"])

    def test_powershell_bare_command_exits_with_utf8(self) -> None:
        started = terminal.start_process(
            "powershell.exe",
            ["-NoLogo", "-NoProfile", "Write-Output", "'PS_BARE_مرحبا_αβ'"],
            mode="pipe",
            wait_initial_ms=5000,
            ring_buffer_bytes=8192,
        )
        sid = started["session_id"]
        self.addCleanup(lambda: terminal.terminate_session(sid, remove=True))
        self.assertTrue(started["ok"])
        self.assertTrue(started["powershell_utf8_bootstrapped"])
        self.assertNotIn("-NoExit", started["argv"])
        deadline = time.monotonic() + 4.0
        cur_status = started["status"]
        out = started["output"]
        cur = started["next_cursor"]
        while cur_status == "running" and time.monotonic() < deadline:
            more = terminal.read_process_output(sid, cursor=cur, wait_ms=200)
            out += more["output"]
            cur = more["next_cursor"]
            cur_status = more["status"]
        self.assertEqual(cur_status, "exited")
        self.assertIn("PS_BARE_مرحبا_αβ", out)

    def test_batch_cmd_and_npm_cmd_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spaced = Path(tmp) / "batch dir"
            spaced.mkdir(parents=True, exist_ok=True)
            bat = spaced / "run test.cmd"
            bat.write_text(
                '@echo off\r\necho BAT_1="%~1"\r\necho BAT_2="%~2"\r\n',
                encoding="utf-8",
            )
            res = terminal.start_process(
                bat,
                ["hello world", "x&y"],
                cwd=spaced,
                mode="pipe",
                wait_initial_ms=2500,
                ring_buffer_bytes=8192,
            )
            sid = res["session_id"]
            self.addCleanup(lambda: terminal.terminate_session(sid, remove=True))
            self.assertTrue(res["ok"])
            self.assertTrue(res["wrapped_via_cmd"])
            self.assertEqual(res["status"], "exited")
            self.assertEqual(res["exit_code"], 0)
            self.assertIn('BAT_1="hello world"', res["stdout"])
            self.assertIn('BAT_2="x&y"', res["stdout"])

        npm_path = shutil.which("npm.cmd")
        if npm_path:
            npm_res = terminal.start_process(
                "npm.cmd",
                ["--version"],
                mode="pipe",
                wait_initial_ms=5000,
                ring_buffer_bytes=8192,
            )
            npm_sid = npm_res["session_id"]
            self.addCleanup(lambda: terminal.terminate_session(npm_sid, remove=True))
            self.assertTrue(npm_res["ok"])
            self.assertTrue(npm_res["wrapped_via_cmd"])
            deadline = time.monotonic() + 5.0
            st = npm_res["status"]
            out = npm_res["stdout"]
            cur = npm_res["next_stdout_cursor"]
            while st == "running" and time.monotonic() < deadline:
                more = terminal.read_process_output(npm_sid, cursor=cur, stream="stdout", wait_ms=200)
                out += more["output"]
                cur = more["next_cursor"]
                st = more["status"]
            self.assertEqual(st, "exited")
            self.assertEqual(more["exit_code"] if "more" in locals() else npm_res["exit_code"], 0)
            self.assertRegex(out.strip(), r"^\d+\.\d+\.\d+")


if __name__ == "__main__":
    unittest.main(verbosity=2)
