from __future__ import annotations

import json
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYTHON = Path(sys.executable)


class McpSurfaceSmokeTests(unittest.TestCase):
    def test_stdio_initialize_list_tools_and_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_override = dict(**__import__("os").environ)
            env_override["GNE_LEDGER_DB"] = str(Path(tmp) / "stdio_ledger.sqlite3")
            proc = subprocess.Popen(
                [str(PYTHON), str(ROOT / "gne_mcp.py")],
                cwd=str(ROOT),
                env=env_override,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            lines: queue.Queue[str] = queue.Queue()

            def reader():
                assert proc.stdout is not None
                for line in proc.stdout:
                    lines.put(line)

            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            started = time.perf_counter()

            def send(payload):
                assert proc.stdin is not None
                proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                proc.stdin.flush()

            def receive():
                line = lines.get(timeout=8)
                return json.loads(line)

            try:
                send({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "gne-smoke", "version": "1"},
                    },
                })
                initialized = receive()
                self.assertEqual(initialized["id"], 1)
                self.assertIn("result", initialized)
                send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
                send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                listed = receive()
                self.assertEqual(listed["id"], 2)
                tools_by_name = {item["name"]: item for item in listed["result"]["tools"]}
                self.assertEqual(len(tools_by_name), 19)
                for expected_name in (
                    "gne_host_capabilities", "gne_fs_read", "gne_fs_read_multi", "gne_fs_write",
                    "gne_fs_edit_block", "gne_fs_undo", "gne_fs_list", "gne_fs_stat", "gne_fs_move",
                    "gne_search_start", "gne_search_read", "gne_search_stop",
                    "gne_term_start", "gne_term_interact", "gne_term_read", "gne_term_list", "gne_term_terminate",
                    "gne_process_list", "gne_process_kill",
                ):
                    self.assertIn(expected_name, tools_by_name)

                # Schema assertions for expanded fs_list & search_start options
                search_props = tools_by_name["gne_search_start"]["inputSchema"]["properties"]
                for k in ("timeout_seconds", "case_sensitive", "regex", "hidden", "no_ignore", "rg_path", "expected_rg_sha256"):
                    self.assertIn(k, search_props)
                list_props = tools_by_name["gne_fs_list"]["inputSchema"]["properties"]
                for k in ("recursive", "max_depth", "max_entries", "include_hidden", "follow_symlinks", "pattern"):
                    self.assertIn(k, list_props)

                startup_seconds = time.perf_counter() - started
                send({
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "gne_host_capabilities", "arguments": {}},
                })
                called = receive()
                self.assertEqual(called["id"], 3)
                self.assertEqual(called["result"]["structuredContent"]["schema"], "gne.host-capabilities.v1")

                sample_file = Path(tmp) / "stdio_sample.txt"
                send({
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "gne_fs_write", "arguments": {"path": str(sample_file), "content": "alpha\nbeta\n"}},
                })
                wr = receive()
                self.assertTrue(wr["result"]["structuredContent"]["ok"])

                send({
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "gne_fs_read", "arguments": {"path": str(sample_file), "length": 2, "max_bytes": 4096}},
                })
                fs_read = receive()
                self.assertTrue(fs_read["result"]["structuredContent"]["ok"])
                self.assertEqual(fs_read["result"]["structuredContent"]["content"], "alpha\nbeta\n")

                send({
                    "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                    "params": {"name": "gne_search_start", "arguments": {"root": "gne", "query": "Gateway Native", "glob": "README.md", "max_results": 5, "timeout_seconds": 15}},
                })
                search_start = receive()
                search_id = search_start["result"]["structuredContent"]["search_id"]
                send({
                    "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                    "params": {"name": "gne_search_read", "arguments": {"search_id": search_id, "limit": 5}},
                })
                search_read = receive()
                self.assertTrue(search_read["result"]["structuredContent"]["ok"])
                self.assertTrue(search_read["result"]["structuredContent"]["results"])
                send({
                    "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                    "params": {"name": "gne_search_stop", "arguments": {"search_id": search_id}},
                })
                self.assertTrue(receive()["result"]["structuredContent"]["ok"])

                send({
                    "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                    "params": {"name": "gne_term_list", "arguments": {}},
                })
                self.assertTrue(receive()["result"]["structuredContent"]["ok"])

                send({
                    "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                    "params": {"name": "gne_process_list", "arguments": {"limit": 5, "include_cmdline": False}},
                })
                plist = receive()
                self.assertTrue(plist["result"]["structuredContent"]["ok"])

                print("GNE MCP cold initialize+list_tools seconds:", round(startup_seconds, 3))
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
