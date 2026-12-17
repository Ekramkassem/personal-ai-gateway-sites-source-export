"""Unit tests for Gateway/gne/proc.py (lightweight, single sleeping child)."""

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

from gne import proc  # noqa: E402

_PYTHON_EXE = getattr(sys, "_base_executable", sys.executable)


class ProcTests(unittest.TestCase):
    def _spawn_tiny_sleeper(self) -> subprocess.Popen[bytes]:
        p = subprocess.Popen(
            [_PYTHON_EXE, "-c", "import time; time.sleep(20)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        self.addCleanup(self._cleanup_popen, p)
        return p

    @staticmethod
    def _cleanup_popen(p: subprocess.Popen[bytes]) -> None:
        if p.poll() is None:
            try:
                p.kill()
                p.wait(timeout=2)
            except Exception:
                pass

    def test_list_and_get_process_info(self) -> None:
        res = proc.list_processes(pid=os.getpid())
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 1)
        entry = res["processes"][0]
        self.assertEqual(entry["pid"], os.getpid())
        self.assertIsInstance(entry["create_time"], float)
        json.dumps(res)

        limited = proc.list_processes(limit=5, include_cmdline=False)
        self.assertTrue(limited["ok"])
        self.assertLessEqual(limited["count"], 5)
        json.dumps(limited)

        info = proc.get_process_info(os.getpid())
        self.assertTrue(info["ok"])
        self.assertEqual(info["process"]["pid"], os.getpid())

        missing = proc.get_process_info(99999999)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"], "process_not_found")

    def test_kill_process_verifies_create_time_and_guards(self) -> None:
        with self.assertRaises(ValueError):
            proc.kill_process(os.getpid(), 1.0)
        with self.assertRaises(ValueError):
            proc.kill_process(4, 1.0)
        with self.assertRaises(ValueError):
            proc.kill_process(0, 1.0)
        with self.assertRaises(ValueError):
            proc.kill_process(999999, -5.0)
        with self.assertRaises(TypeError):
            proc.kill_process(999999, True)  # type: ignore[arg-type]

        missing = proc.kill_process(99999999, 12345.0)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"], "process_not_found")

        child = self._spawn_tiny_sleeper()
        snap = proc.list_processes(pid=child.pid)
        self.assertEqual(snap["count"], 1)
        actual_ct = snap["processes"][0]["create_time"]

        # Mismatched create_time must refuse and leave the child untouched.
        mismatch = proc.kill_process(child.pid, actual_ct - 60.0)
        self.assertFalse(mismatch["ok"])
        self.assertEqual(mismatch["error"], "create_time_mismatch")
        self.assertIsNone(child.poll())

        # Matching create_time terminates the child cleanly.
        killed = proc.kill_process(child.pid, actual_ct)
        self.assertTrue(killed["ok"])
        self.assertEqual(killed["remaining_processes"], 0)
        child.wait(timeout=3)
        json.dumps(killed)

    def test_terminate_process_tree(self) -> None:
        with self.assertRaises(ValueError):
            proc.terminate_process_tree(os.getpid())
        with self.assertRaises(ValueError):
            proc.terminate_process_tree(4)

        child = self._spawn_tiny_sleeper()
        res = proc.terminate_process_tree(child.pid, grace_seconds=0.5)
        self.assertTrue(res["ok"])
        self.assertEqual(res["remaining_processes"], 0)
        child.wait(timeout=3)
        json.dumps(res)

    def test_win32_ctypes_fallback_without_psutil(self) -> None:
        psutil_ct = proc.get_process_info(os.getpid())["process"]["create_time"]
        with patch.object(proc, "_get_psutil", return_value=None):
            listed = proc.list_processes(pid=os.getpid())
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["backend"], "win32_ctypes")
            self.assertEqual(listed["count"], 1)
            win_ct = listed["processes"][0]["create_time"]
            self.assertIsInstance(win_ct, float)
            self.assertAlmostEqual(win_ct, psutil_ct, delta=0.05)

            info = proc.get_process_info(os.getpid())
            self.assertTrue(info["ok"])
            self.assertEqual(info["backend"], "win32_ctypes")
            self.assertEqual(info["process"]["pid"], os.getpid())
            self.assertTrue(info["process"]["exe"])
            self.assertIsNone(info["process"]["cmdline"])
            self.assertIsNone(info["process"]["username"])

            child = self._spawn_tiny_sleeper()
            child_ct = proc.get_process_info(child.pid)["process"]["create_time"]
            mismatch = proc.kill_process(child.pid, child_ct - 60.0)
            self.assertFalse(mismatch["ok"])
            self.assertEqual(mismatch["error"], "create_time_mismatch")
            self.assertIsNone(child.poll())

            killed = proc.kill_process(child.pid, child_ct)
            self.assertTrue(killed["ok"])
            self.assertEqual(killed["backend"], "win32_ctypes")
            self.assertEqual(killed["remaining_processes"], 0)
            child.wait(timeout=3)

            child2 = self._spawn_tiny_sleeper()
            tree_res = proc.terminate_process_tree(child2.pid, grace_seconds=0.5)
            self.assertTrue(tree_res["ok"])
            self.assertEqual(tree_res["backend"], "win32_ctypes")
            self.assertEqual(tree_res["remaining_processes"], 0)
            child2.wait(timeout=3)
            json.dumps(tree_res)

    def test_dead_root_still_cleans_surviving_grandchild(self) -> None:
        code = (
            "import subprocess, sys; "
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
            "creationflags=subprocess.CREATE_NO_WINDOW); "
            "print(c.pid, flush=True)"
        )
        for use_win32_only in (False, True):
            with self.subTest(use_win32_only=use_win32_only):
                t0 = time.time() - 1.0
                parent = subprocess.Popen(
                    [_PYTHON_EXE, "-c", code],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                self.addCleanup(lambda p=parent: p.stdout and p.stdout.close())
                self.addCleanup(lambda p=parent: p.poll() is None and p.kill())

                line = parent.stdout.readline().strip() if parent.stdout else ""
                grandchild_pid = int(line)
                self.addCleanup(
                    lambda g=grandchild_pid: proc.terminate_process_tree(g, grace_seconds=0.2)
                    if proc.get_process_info(g)["ok"]
                    else None
                )
                parent.wait(timeout=3)

                if use_win32_only:
                    with patch.object(proc, "_get_psutil", return_value=None):
                        desc = proc.list_descendants(parent.pid, min_create_time=t0)
                        self.assertIn(grandchild_pid, desc)
                        res = proc.terminate_process_tree(
                            parent.pid, grace_seconds=0.5, min_create_time=t0
                        )
                        self.assertEqual(res["backend"], "win32_ctypes")
                        self.assertEqual(res["method"], "win32_tree")
                else:
                    desc = proc.list_descendants(parent.pid, min_create_time=t0)
                    self.assertIn(grandchild_pid, desc)
                    res = proc.terminate_process_tree(
                        parent.pid, grace_seconds=0.5, min_create_time=t0
                    )
                    self.assertIn(res["method"], ("psutil_tree", "win32_tree"))

                self.assertTrue(res["ok"])
                self.assertEqual(res["remaining_processes"], 0)
                self.assertFalse(proc.get_process_info(grandchild_pid)["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
