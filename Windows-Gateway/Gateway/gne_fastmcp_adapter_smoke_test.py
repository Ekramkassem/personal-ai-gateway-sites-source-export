from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from fastmcp import FastMCP
    _FASTMCP_FLAVOR = "fastmcp"
except ImportError:
    from mcp.server.fastmcp import FastMCP  # type: ignore[no-redef]
    _FASTMCP_FLAVOR = "mcp.server.fastmcp"


def _tool_schema(tool) -> dict:
    return getattr(tool, "parameters", None) or getattr(tool, "inputSchema", {})


def _call_tool(app, name: str, arguments: dict) -> dict:
    res = asyncio.run(app.call_tool(name, arguments))
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
        return res[1]
    if hasattr(res, "structured_content") and isinstance(res.structured_content, dict):
        return res.structured_content
    if hasattr(res, "content") and res.content:
        return json.loads(res.content[0].text)
    if isinstance(res, list) and res:
        return json.loads(res[0].text)
    raise AssertionError(f"Unexpected call_tool response for {name}: {res!r}")


class FastMcpAdapterSmokeTests(unittest.TestCase):
    def test_register_schemas_and_all_19_tool_calls_on_existing_fastmcp(self):
        probe = subprocess.run(
            [sys.executable, "-c",
             "import sys; from fastmcp import FastMCP; from gne.fastmcp_adapter import register_gne_tools; "
             "app=FastMCP('gne-lazy-import-probe'); register_gne_tools(app); "
             "assert 'gne.fs' not in sys.modules; assert 'gne.terminal' not in sys.modules"],
            cwd=str(ROOT),
            env={**os.environ, "PYTHONPATH": str(ROOT)},
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr or probe.stdout)

        from gne import ledger
        from gne.fastmcp_adapter import TOOL_SPECS, register_gne_tools

        app = FastMCP("gne-fastmcp-adapter-smoke")
        names = register_gne_tools(app)
        self.assertEqual(len(names), 19)
        self.assertEqual(len(set(names)), 19)
        self.assertEqual(set(names), set(TOOL_SPECS))

        tools = asyncio.run(app.list_tools())
        self.assertEqual(len(tools), 19)
        by_name = {tool.name: tool for tool in tools}
        self.assertEqual(set(by_name), set(TOOL_SPECS))

        # Verify key adapter schemas
        fs_read_schema = _tool_schema(by_name["gne_fs_read"])
        self.assertIn("path", fs_read_schema["properties"])
        self.assertIn("path", fs_read_schema["required"])

        fs_list_schema = _tool_schema(by_name["gne_fs_list"])
        for opt in ("path", "recursive", "max_depth", "max_entries", "include_hidden", "follow_symlinks", "pattern"):
            self.assertIn(opt, fs_list_schema["properties"])
        self.assertEqual(fs_list_schema["required"], ["path"])

        search_schema = _tool_schema(by_name["gne_search_start"])
        for opt in (
            "root", "query", "glob", "max_results", "context_lines",
            "case_sensitive", "regex", "hidden", "no_ignore",
            "timeout_seconds", "rg_path", "expected_rg_sha256",
        ):
            self.assertIn(opt, search_schema["properties"])
        self.assertEqual(search_schema["properties"]["timeout_seconds"].get("default"), 60.0)
        self.assertEqual(set(search_schema["required"]), {"root", "query"})

        term_start_schema = _tool_schema(by_name["gne_term_start"])
        for opt in ("executable", "argv", "cwd", "mode", "timeout_seconds", "cols", "rows", "wait_initial_ms"):
            self.assertIn(opt, term_start_schema["properties"])

        term_read_schema = _tool_schema(by_name["gne_term_read"])
        for opt in ("session_id", "cursor", "max_bytes", "stream", "stdout_cursor", "stderr_cursor", "wait_ms"):
            self.assertIn(opt, term_read_schema["properties"])

        kill_schema = _tool_schema(by_name["gne_process_kill"])
        for opt in ("pid", "create_time", "tree", "force", "grace_seconds", "tolerance_seconds"):
            self.assertIn(opt, kill_schema["properties"])

        # Host capabilities
        host_payload = _call_tool(app, "gne_host_capabilities", {})
        self.assertEqual(host_payload["schema"], "gne.host-capabilities.v1")
        self.assertIn("is_user_an_admin", host_payload["windows"])
        self.assertTrue(host_payload["ripgrep"]["ok"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            old_ledger = ledger._DEFAULT_LEDGER
            old_db_env = os.environ.get("GNE_LEDGER_DB")
            ledger.configure_default_ledger(tmp_dir / "smoke_ledger.sqlite3")
            try:
                # Filesystem write / read / read_multi / edit / undo / list / stat / move
                file_a = tmp_dir / "alpha.txt"
                file_b = tmp_dir / "beta.txt"
                moved_b = tmp_dir / "moved_beta.txt"

                wr_a = _call_tool(app, "gne_fs_write", {"path": str(file_a), "content": "line1\nMARKER_VAL = 1\n", "run_id": "smoke"})
                self.assertTrue(wr_a["ok"])
                wr_b = _call_tool(app, "gne_fs_write", {"path": str(file_b), "content": "beta_body\n", "run_id": "smoke"})
                self.assertTrue(wr_b["ok"])

                rd_a = _call_tool(app, "gne_fs_read", {"path": str(file_a), "length": 10, "max_bytes": 4096})
                self.assertTrue(rd_a["ok"])
                self.assertIn("MARKER_VAL = 1", rd_a["content"])

                rd_m = _call_tool(app, "gne_fs_read_multi", {"paths": [str(file_a), str(file_b)]})
                self.assertTrue(rd_m["ok"])
                self.assertEqual(rd_m["succeeded"], 2)

                ed = _call_tool(app, "gne_fs_edit_block", {
                    "path": str(file_a),
                    "old_string": "MARKER_VAL = 1",
                    "new_string": "MARKER_VAL = 2",
                    "expected_replacements": 1,
                    "run_id": "smoke",
                })
                self.assertTrue(ed["ok"] and ed["applied"])
                self.assertIn("MARKER_VAL = 2", file_a.read_text(encoding="utf-8"))

                undone = _call_tool(app, "gne_fs_undo", {"undo_id": ed["undo_id"]})
                self.assertTrue(undone["ok"] and undone["undone"])
                self.assertIn("MARKER_VAL = 1", file_a.read_text(encoding="utf-8"))

                listed = _call_tool(app, "gne_fs_list", {"path": str(tmp_dir), "pattern": "*.txt"})
                self.assertTrue(listed["ok"])
                self.assertGreaterEqual(listed["count"], 2)

                st = _call_tool(app, "gne_fs_stat", {"path": str(file_a)})
                self.assertTrue(st["ok"] and st["exists"])

                mv = _call_tool(app, "gne_fs_move", {"source": str(file_b), "destination": str(moved_b), "run_id": "smoke"})
                self.assertTrue(mv["ok"] and mv["moved"])
                self.assertTrue(moved_b.exists() and not file_b.exists())

                # Search start / read / stop
                s_start = _call_tool(app, "gne_search_start", {
                    "root": str(tmp_dir),
                    "query": "MARKER_VAL",
                    "glob": "*.txt",
                    "timeout_seconds": 15.0,
                })
                self.assertTrue(s_start["ok"])
                sid_search = s_start["search_id"]
                s_read = _call_tool(app, "gne_search_read", {"search_id": sid_search, "offset": 0, "limit": 10})
                self.assertTrue(s_read["ok"])
                self.assertGreaterEqual(s_read["count"], 1)
                s_stop = _call_tool(app, "gne_search_stop", {"search_id": sid_search})
                self.assertTrue(s_stop["ok"] and s_stop["stopped"])

                # Terminal start / interact / read / list / terminate
                py_exe = getattr(sys, "_base_executable", sys.executable)
                t_start = _call_tool(app, "gne_term_start", {
                    "executable": str(py_exe),
                    "argv": ["-u", "-i", "-q"],
                    "cwd": str(tmp_dir),
                    "mode": "pipe",
                    "timeout_seconds": 20.0,
                })
                self.assertTrue(t_start["ok"])
                term_id = t_start["session_id"]
                try:
                    t_inter = _call_tool(app, "gne_term_interact", {
                        "session_id": term_id,
                        "input_text": "print('GNE_TERM_OK')\n",
                        "wait_ms": 800,
                    })
                    self.assertTrue(t_inter["ok"])
                    t_read = _call_tool(app, "gne_term_read", {
                        "session_id": term_id,
                        "cursor": 0,
                        "stream": "combined",
                        "wait_ms": 500,
                    })
                    self.assertTrue(t_read["ok"])
                    self.assertIn("GNE_TERM_OK", t_read["output"])

                    t_list = _call_tool(app, "gne_term_list", {})
                    self.assertTrue(t_list["ok"])
                    self.assertTrue(any(s["session_id"] == term_id for s in t_list["sessions"]))
                finally:
                    t_term = _call_tool(app, "gne_term_terminate", {"session_id": term_id, "remove": True})
                    self.assertTrue(t_term["ok"])

                # Process list / kill on disposable child
                child = subprocess.Popen(
                    [str(py_exe), "-c", "import time; time.sleep(20)"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                try:
                    plist = _call_tool(app, "gne_process_list", {"pid": child.pid})
                    self.assertTrue(plist["ok"])
                    self.assertEqual(plist["count"], 1)
                    ct = plist["processes"][0]["create_time"]
                    pkill = _call_tool(app, "gne_process_kill", {"pid": child.pid, "create_time": ct})
                    self.assertTrue(pkill["ok"])
                    child.wait(timeout=3)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=2)
            finally:
                ledger._DEFAULT_LEDGER = old_ledger
                if old_db_env is not None:
                    os.environ["GNE_LEDGER_DB"] = old_db_env


if __name__ == "__main__":
    unittest.main(verbosity=2)
