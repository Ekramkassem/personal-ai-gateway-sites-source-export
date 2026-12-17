"""Unit tests for Gateway/gne/search.py and package import lightness."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GATEWAY_DIR = str(Path(__file__).resolve().parent.parent)
if GATEWAY_DIR not in sys.path:
    sys.path.insert(0, GATEWAY_DIR)

from gne import search  # noqa: E402


class TestSearch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_import_light_no_gateway_fastmcp_or_rg_spawn(self) -> None:
        code = (
            "import sys; sys.path.insert(0, r'" + GATEWAY_DIR + "'); "
            "import gne.fs, gne.edit, gne.search, gne.ledger; "
            "bad = [m for m in sys.modules if m.startswith('gateway') or 'fastmcp' in m or m == 'mcp']; "
            "assert not bad, f'unexpected imports: {bad}'; "
            "assert gne.search._MANAGER is None; "
            "assert gne.ledger._DEFAULT_LEDGER is None; "
            "print('OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "OK")

    def test_standalone_rg_resolver_without_path(self) -> None:
        # Even with empty PATH, standalone resolver should find rg.exe on this machine
        old_path = os.environ.get("PATH", "")
        old_gne_rg = os.environ.pop("GNE_RG_PATH", None)
        old_rg = os.environ.pop("RIPGREP_PATH", None)
        try:
            os.environ["PATH"] = ""
            resolved = search.resolve_rg_path()
        finally:
            os.environ["PATH"] = old_path
            if old_gne_rg is not None:
                os.environ["GNE_RG_PATH"] = old_gne_rg
            if old_rg is not None:
                os.environ["RIPGREP_PATH"] = old_rg
        self.assertIsNotNone(resolved, "Expected standalone rg.exe to resolve even with empty PATH")
        self.assertTrue(Path(resolved).is_file())

    def test_resolve_rg_info_version_and_sha256_pin(self) -> None:
        info = search.resolve_rg_info()
        if not info["ok"]:
            self.skipTest("rg.exe not available")
        self.assertTrue(info["path"])
        self.assertRegex(info["sha256"], r"^[0-9a-f]{64}$")
        self.assertGreater(info["size"], 0)
        self.assertTrue(info["version"], info)
        self.assertFalse(info["pin_verified"])

        # Matching pin (via explicit arg and via GNE_RG_SHA256 env var, uppercase accepted)
        pinned = search.resolve_rg_info(info["path"], expected_sha256=info["sha256"].upper())
        self.assertTrue(pinned["ok"])
        self.assertTrue(pinned["pin_verified"])

        old_pin = os.environ.get("GNE_RG_SHA256")
        try:
            os.environ["GNE_RG_SHA256"] = info["sha256"]
            env_pinned = search.resolve_rg_info()
            self.assertTrue(env_pinned["ok"])
            self.assertTrue(env_pinned["pin_verified"])

            os.environ["GNE_RG_SHA256"] = "0" * 64
            bad_pin = search.resolve_rg_info()
            self.assertFalse(bad_pin["ok"])
            self.assertEqual(bad_pin["error"], "ripgrep_sha256_mismatch")

            (self.root / "x.txt").write_text("hello", encoding="utf-8")
            bad_start = search.search_start(self.root, "hello")
            self.assertFalse(bad_start["ok"])
            self.assertEqual(bad_start["error"], "ripgrep_sha256_mismatch")
        finally:
            if old_pin is None:
                os.environ.pop("GNE_RG_SHA256", None)
            else:
                os.environ["GNE_RG_SHA256"] = old_pin

    def test_search_pagination_glob_context_and_cap(self) -> None:
        rg = search.resolve_rg_path()
        if not rg:
            self.skipTest("rg.exe not available")

        py_file = self.root / "alpha.py"
        txt_file = self.root / "ignore.txt"
        py_lines = []
        for i in range(25):
            py_lines.append(f"# pre-{i}\n")
            py_lines.append(f"value_{i} = 'GNE_TOKEN_{i}'\n")
            py_lines.append(f"# post-{i}\n")
        py_file.write_text("".join(py_lines), encoding="utf-8")
        txt_file.write_text("GNE_TOKEN_ignored\n", encoding="utf-8")

        started = search.search_start(
            self.root,
            r"GNE_TOKEN_\d+",
            glob="*.py",
            max_results=12,
            context_lines=1,
        )
        self.assertTrue(started["ok"], started)
        sid = started["search_id"]

        page1 = search.search_read(sid, offset=0, limit=5)
        self.assertTrue(page1["ok"])
        self.assertEqual(page1["count"], 5)
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["next_offset"], 5)
        self.assertTrue(all(r["path"].endswith("alpha.py") for r in page1["results"]))
        self.assertTrue(page1["context"])

        page2 = search.search_read(sid, offset=5, limit=10)
        self.assertTrue(page2["ok"])
        # Capped at max_results=12 -> 7 remaining items
        self.assertEqual(page2["count"], 7)
        self.assertTrue(page2["truncated"])
        self.assertFalse(page2["has_more"])

        stopped = search.search_stop(sid)
        self.assertTrue(stopped["ok"])
        self.assertTrue(stopped["stopped"])

    def test_deferred_lazy_execution_and_cancel(self) -> None:
        rg = search.resolve_rg_path()
        if not rg:
            self.skipTest("rg.exe not available")

        f = self.root / "lazy.txt"
        f.write_text("needle_one\nneedle_two\n", encoding="utf-8")

        deferred = search.search_start(self.root, "needle_", defer=True)
        self.assertTrue(deferred["ok"])
        self.assertEqual(deferred["status"], "pending")

        # Stopping a deferred search never even spawns rg.exe
        stop_pending = search.search_stop(deferred["search_id"])
        self.assertTrue(stop_pending["ok"])
        self.assertEqual(stop_pending["status"], "stopped")
        self.assertEqual(stop_pending["total_loaded"], 0)

        # Deferred search runs on first search_read
        deferred2 = search.search_start(self.root, "needle_", defer=True)
        page = search.search_read(deferred2["search_id"], offset=0, limit=10)
        self.assertTrue(page["ok"])
        self.assertEqual(page["count"], 2)

    def test_concurrent_stderr_drain_no_deadlock_over_pipe_buffer(self) -> None:
        # Simulate a child that writes >32 KiB to stderr BEFORE writing a JSON match to stdout
        py_script = (
            "import sys, json; "
            "sys.stderr.write('WARN: ' + ('x' * 32768) + '\\n'); sys.stderr.flush(); "
            "sys.stdout.write(json.dumps({'type': 'match', 'data': {"
            "'path': {'text': 'a.txt'}, 'line_number': 1, 'absolute_offset': 0, "
            "'lines': {'text': 'hello\\n'}, 'submatches': [{'match': {'text': 'hello'}, 'start': 0, 'end': 5}]"
            "}}) + '\\n'); sys.stdout.flush()"
        )
        sess = search.SearchSession(
            search_id="stderr-deadlock-test",
            root=str(self.root),
            query="hello",
            rg_path=sys.executable,
            argv=[sys.executable, "-c", py_script],
            max_results=10,
            context_lines=0,
            timeout_seconds=5.0,
        )
        sess.start()
        page = sess.read_page(0, 10, wait_seconds=3.0)
        self.assertTrue(page["ok"])
        self.assertEqual(page["status"], "completed")
        self.assertEqual(page["count"], 1)
        self.assertLessEqual(sess._stderr_bytes, search.MAX_STDERR_BYTES)

    def test_wall_clock_timeout_fires_with_zero_stdout(self) -> None:
        # Process emits nothing on stdout and sleeps -> wall-clock timer must terminate it
        sess = search.SearchSession(
            search_id="zero-match-timeout-test",
            root=str(self.root),
            query="never",
            rg_path=sys.executable,
            argv=[sys.executable, "-c", "import time; time.sleep(10)"],
            max_results=10,
            context_lines=0,
            timeout_seconds=0.2,
        )
        sess.start()
        page = sess.read_page(0, 10, wait_seconds=2.0)
        self.assertEqual(page["status"], "error")
        self.assertEqual(page["error"], "search_timeout")
        self.assertTrue(page["truncated"])

    def test_active_session_cap_context_bound_and_shutdown_all(self) -> None:
        rg = search.resolve_rg_path()
        if not rg:
            self.skipTest("rg.exe not available")

        # Test independent contexts bound
        sess = search.SearchSession(
            search_id="ctx-bound-test",
            root=str(self.root),
            query="q",
            rg_path=rg,
            argv=[
                sys.executable,
                "-c",
                "import json; "
                "[print(json.dumps({'type':'context','data':{'path':{'text':'a.py'},'line_number':i,'lines':{'text':'x\\n'}}})) for i in range(10)]",
            ],
            max_results=10,
            context_lines=1,
            max_context_entries=3,
            timeout_seconds=5.0,
        )
        sess.start()
        page = sess.read_page(0, 10, wait_seconds=2.0)
        self.assertEqual(len(sess.contexts), 3)
        self.assertTrue(page["contexts_truncated"])

        # Test active session cap (MAX_ACTIVE_SESSIONS) and shutdown_all_searches cleanup
        f = self.root / "cap.txt"
        f.write_text("cap_item\n", encoding="utf-8")
        # Clear any finished sessions doesn't matter; create deferred pending sessions up to cap
        created_ids: list[str] = []
        try:
            for _ in range(search.MAX_ACTIVE_SESSIONS + 2):
                res = search.search_start(self.root, "cap_item", defer=True)
                if not res["ok"]:
                    self.assertEqual(res["error"], "too_many_active_searches")
                    break
                created_ids.append(res["search_id"])
            else:
                self.fail("Expected too_many_active_searches cap to trigger")
        finally:
            stopped = search.shutdown_all_searches()
            self.assertTrue(stopped["ok"])
            self.assertGreaterEqual(stopped["stopped_count"], len(created_ids))


if __name__ == "__main__":
    unittest.main()
