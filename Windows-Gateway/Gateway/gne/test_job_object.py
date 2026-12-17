"""Unit and host-probe tests for Gateway/gne/job_object.py."""

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

_GATEWAY_DIR = str(Path(__file__).resolve().parent.parent)
if _GATEWAY_DIR not in sys.path:
    sys.path.insert(0, _GATEWAY_DIR)

from gne import job_object, proc  # noqa: E402

_BASE_PY = Path(sys.base_prefix) / "python.exe"
_PYTHON_EXE = str(_BASE_PY) if _BASE_PY.is_file() else str(Path(getattr(sys, "_base_executable", sys.executable)).resolve())


class JobObjectTests(unittest.TestCase):
    def test_probe_current_host_job_capabilities(self) -> None:
        caps = job_object.probe_job_capabilities(force_refresh=True)
        self.assertTrue(caps["platform_windows"])
        self.assertEqual(caps["pid"], os.getpid())
        self.assertIn("current_process_in_job", caps)
        self.assertTrue(caps["os_supports_nested_jobs"])
        self.assertTrue(caps["can_create_job"])
        self.assertTrue(caps["kill_on_job_close_supported"])
        self.assertIn("process_elevated", caps)
        json.dumps(caps)

    def test_job_object_lifecycle_and_nested_tree_termination(self) -> None:
        job = job_object.JobObject(kill_on_job_close=True)
        self.addCleanup(job.close)
        self.assertTrue(job.kill_on_job_close_applied)
        self.assertEqual(job.active_process_count(), 0)

        code = (
            "import subprocess, sys, time; "
            "sys.stdin.readline(); "
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
            "creationflags=subprocess.CREATE_NO_WINDOW); "
            "print(c.pid, flush=True); time.sleep(20)"
        )
        parent = subprocess.Popen(
            [_PYTHON_EXE, "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.addCleanup(lambda: parent.stdin and parent.stdin.close())
        self.addCleanup(lambda: parent.stdout and parent.stdout.close())
        self.addCleanup(lambda: parent.poll() is None and parent.kill())

        assigned, err = job.assign_pid(parent.pid)
        self.assertTrue(assigned, f"assign_pid failed with WinError {err}")

        assert parent.stdin is not None
        parent.stdin.write("\n")
        parent.stdin.flush()

        line = parent.stdout.readline().strip() if parent.stdout else ""
        grandchild_pid = int(line)
        self.addCleanup(lambda: proc.terminate_process_tree(grandchild_pid, grace_seconds=0.2) if proc.get_process_info(grandchild_pid)["ok"] else None)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cnt = job.active_process_count()
            if cnt is not None and cnt >= 2:
                break
            time.sleep(0.05)
        self.assertGreaterEqual(job.active_process_count() or 0, 2)

        cleanup = job_object.cleanup_job_and_process(
            parent.pid,
            job,
            job_assigned=True,
        )
        self.assertTrue(cleanup["ok"])
        self.assertEqual(cleanup["method"], "job_object")
        self.assertEqual(cleanup["remaining_processes"], 0)
        self.assertTrue(job.closed)
        parent.wait(timeout=3)
        self.assertFalse(
            proc.get_process_info(grandchild_pid)["ok"],
            f"grandchild {grandchild_pid} survived cleanup (python={_PYTHON_EXE})",
        )

        # Idempotent second close must be a safe no-op.
        job.close()

    def test_graceful_fallback_when_assign_fails(self) -> None:
        real_k32 = job_object._kernel32()

        class _DenyAssignK32:
            def __getattr__(self, name: str):
                return getattr(real_k32, name)

            @staticmethod
            def AssignProcessToJobObject(h_job, h_proc):
                ctypes.set_last_error(job_object.ERROR_ACCESS_DENIED)
                return 0

        child = subprocess.Popen(
            [_PYTHON_EXE, "-c", "import time; time.sleep(20)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.addCleanup(lambda: child.poll() is None and child.kill())

        job = job_object.JobObject(kill_on_job_close=True)
        self.addCleanup(job.close)

        with patch.object(job_object, "_kernel32", return_value=_DenyAssignK32()):
            assigned, err = job.assign_pid(child.pid)
        self.assertFalse(assigned)
        self.assertEqual(err, job_object.ERROR_ACCESS_DENIED)

        cleanup = job_object.cleanup_job_and_process(
            child.pid,
            job,
            job_assigned=False,
            grace_seconds=0.5,
        )
        expected_tree = "psutil_tree" if proc._get_psutil() is not None else "win32_tree"
        self.assertTrue(cleanup["ok"])
        self.assertEqual(cleanup["method"], expected_tree)
        self.assertEqual(cleanup["remaining_processes"], 0)
        child.wait(timeout=3)

    def test_unknown_accounting_preserves_none_and_falls_back(self) -> None:
        real_k32 = job_object._kernel32()

        class _FailAccountingK32:
            def __getattr__(self, name: str):
                return getattr(real_k32, name)

            @staticmethod
            def QueryInformationJobObject(*args):
                ctypes.set_last_error(job_object.ERROR_ACCESS_DENIED)
                return 0

        job = job_object.JobObject(kill_on_job_close=True)
        self.addCleanup(job.close)

        with patch.object(job_object, "_kernel32", return_value=_FailAccountingK32()):
            self.assertIsNone(job.active_process_count())
            self.assertIsNone(job.wait_until_empty(timeout_seconds=0.05))

            unverified = job_object.cleanup_job_and_process(
                None,
                job,
                job_assigned=True,
                grace_seconds=0.2,
            )
            self.assertFalse(unverified["ok"])
            self.assertEqual(unverified["method"], "job_object_unverified")
            self.assertIsNone(unverified["remaining_processes"])
            self.assertTrue(unverified["job_accounting_unknown"])

        # With a real child PID + failed job accounting, must fall back to tree cleanup.
        job2 = job_object.JobObject(kill_on_job_close=True)
        self.addCleanup(job2.close)
        child = subprocess.Popen(
            [_PYTHON_EXE, "-c", "import time; time.sleep(20)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.addCleanup(lambda: child.poll() is None and child.kill())
        assigned, _ = job2.assign_pid(child.pid)
        self.assertTrue(assigned)

        with patch.object(job_object, "_kernel32", return_value=_FailAccountingK32()):
            cleanup = job_object.cleanup_job_and_process(
                child.pid,
                job2,
                job_assigned=True,
                grace_seconds=0.5,
            )
        self.assertTrue(cleanup["ok"])
        self.assertIn(cleanup["method"], ("psutil_tree", "win32_tree", "already_exited"))
        self.assertTrue(cleanup["job_accounting_unknown"])
        self.assertEqual(cleanup["remaining_processes"], 0)
        child.wait(timeout=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
