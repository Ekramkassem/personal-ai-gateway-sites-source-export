from __future__ import annotations

import builtins
import math
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

_GNE_DIR = Path(__file__).resolve().parent
_GATEWAY_DIR = _GNE_DIR.parent
_REPO_ROOT = _GATEWAY_DIR.parent
for _p in (str(_REPO_ROOT), str(_GATEWAY_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


class Stage1HardeningTests(unittest.TestCase):
    def test_01_canonical_package_and_singleton_identity(self) -> None:
        import Gateway.gne.dispatch as pkg_dispatch
        import gne.dispatch as short_dispatch
        from gne import search as short_search
        from Gateway.gne import search as pkg_search
        from gne import terminal as short_term
        from Gateway.gne import terminal as pkg_term

        res1 = pkg_dispatch.invoke("gne_term_list")
        res2 = short_dispatch.invoke("gne_term_list")
        self.assertTrue(res1.get("ok"))
        self.assertTrue(res2.get("ok"))
        self.assertIs(short_term, pkg_term)
        self.assertIs(short_search, pkg_search)
        self.assertIs(short_search._get_manager(), pkg_search._get_manager())
        self.assertIs(short_term._get_manager(create=True), pkg_term._get_manager(create=True))

    def test_02_strict_numeric_validation(self) -> None:
        from gne import search, terminal
        from gne.fastmcp_adapter import TOOL_SPECS

        for bad in (-1.0, math.nan, math.inf, -math.inf, 99999.0):
            with self.assertRaises((ValueError, TypeError)):
                search.search_start(".", "hello", timeout_seconds=bad)
        with self.assertRaises(TypeError):
            search.search_start(".", "hello", timeout_seconds=True)  # type: ignore[arg-type]

        for bad in (-0.1, math.nan, math.inf, 9999.0):
            with self.assertRaises((ValueError, TypeError)):
                search.search_read("nonexistent", wait_seconds=bad)

        for bad in (-1.0, math.nan, math.inf):
            with self.assertRaises((ValueError, TypeError)):
                terminal.start_process(sys.executable, ["-c", "pass"], timeout_seconds=bad)

        kill_params = {p[0]: p[1] for p in TOOL_SPECS["gne_process_kill"][1]}
        self.assertIn("ge=5", repr(kill_params["pid"]))
        self.assertIn("gt=0.0", repr(kill_params["create_time"]))

    def test_02b_dual_import_subprocesses(self) -> None:
        import subprocess

        for first, second in (
            ("gne", "Gateway.gne"),
            ("Gateway.gne", "gne"),
        ):
            code = (
                f"import sys, importlib; "
                f"sys.path.insert(0, r'{_REPO_ROOT}'); sys.path.insert(0, r'{_GATEWAY_DIR}'); "
                f"m1 = importlib.import_module('{first}.terminal'); "
                f"m2 = importlib.import_module('{second}.terminal'); "
                f"assert m1 is m2, (m1, m2); "
                f"s1 = importlib.import_module('{first}.search'); "
                f"s2 = importlib.import_module('{second}.search'); "
                f"assert s1 is s2 and s1._get_manager() is s2._get_manager()"
            )
            proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_03_search_stop_and_job_cleanup(self) -> None:
        from gne import search

        sess = search.SearchSession(
            search_id="test-job-cleanup",
            root=".",
            query="x",
            rg_path="rg.exe",
            argv=["rg.exe", "x"],
            max_results=10,
            context_lines=0,
            timeout_seconds=1.0,
        )
        res = sess.stop()
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "stopped")

    def test_03b_concurrent_stop_timeout_job_close_once(self) -> None:
        import threading
        from gne import search

        class FakeJob:
            def __init__(self) -> None:
                self.terminate_calls = 0
                self.close_calls = 0

            def terminate(self, exit_code: int = 1) -> bool:
                self.terminate_calls += 1
                return True

            def close(self) -> None:
                self.close_calls += 1

        fake_job = FakeJob()
        sess = search.SearchSession(
            search_id="test-job-race",
            root=".",
            query="x",
            rg_path="rg.exe",
            argv=["rg.exe", "x"],
            max_results=10,
            context_lines=0,
            timeout_seconds=1.0,
        )
        sess._job = fake_job  # type: ignore[assignment]
        sess.status = "running"

        t1 = threading.Thread(target=sess._terminate_proc)
        t2 = threading.Thread(target=sess._on_timeout)
        t1.start()
        t2.start()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

        self.assertEqual(fake_job.terminate_calls, 1)
        self.assertEqual(fake_job.close_calls, 1)

    def test_03c_real_rg_search_with_job_object(self) -> None:
        import tempfile
        from gne import search

        rg_info = search.resolve_rg_info(probe_version=False)
        if not rg_info.get("ok"):
            self.skipTest("rg.exe not available on host")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sample.txt"
            p.write_text("hello_gne_stage1_marker\n", encoding="utf-8")
            res = search.search_start(tmp, "hello_gne_stage1_marker", timeout_seconds=5.0)
            self.assertTrue(res.get("ok"), res)
            sid = res["search_id"]
            sess = search._get_manager().get(sid)
            self.assertIsNotNone(sess)
            assert sess is not None
            if os.name == "nt":
                self.assertTrue(sess.job_assigned, sess._job_error)
                self.assertIsNone(sess._job_error)
            read_res = search.search_read(sid, wait_seconds=2.0)
            self.assertTrue(read_res.get("ok"), read_res)
            self.assertGreaterEqual(len(read_res.get("results", [])), 1)
            stop_res = search.search_stop(sid)
            self.assertTrue(stop_res.get("ok"))

    def test_04_diagnostics_win32_fallback_without_psutil(self) -> None:
        from gne import diagnostics

        real_import = builtins.__import__

        def fake_import(name: str, *args, **kwargs):
            if name == "psutil":
                raise ImportError("simulated missing psutil")
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=fake_import):
            res = diagnostics.probe_resources()
        self.assertFalse(res.get("psutil_available", True))
        if os.name == "nt":
            self.assertEqual(res.get("resource_backend"), "win32_ctypes")
            self.assertGreater(res.get("memory_total_bytes", 0), 0)
            self.assertGreater(res.get("process_count", 0), 0)

    def test_05_register_gne_tools_idempotent_and_annotations(self) -> None:
        from gne.fastmcp_adapter import TOOL_ANNOTATIONS, TOOL_SPECS, register_gne_tools

        class DummyMCP:
            def __init__(self) -> None:
                self.tools: dict[str, dict] = {}

            def tool(self, name: str, description: str = "", annotations=None, run_in_thread: bool = False):
                def deco(fn):
                    self.tools[name] = {"fn": fn, "annotations": annotations}
                    return fn
                return deco

        mcp = DummyMCP()
        first = register_gne_tools(mcp)
        second = register_gne_tools(mcp)
        self.assertEqual(len(first), len(TOOL_SPECS))
        self.assertEqual(second, [])
        self.assertEqual(len(mcp.tools), len(TOOL_SPECS))
        self.assertTrue(TOOL_ANNOTATIONS["gne_fs_read"]["readOnlyHint"])
        self.assertFalse(TOOL_ANNOTATIONS["gne_fs_write"]["readOnlyHint"])
        self.assertTrue(TOOL_ANNOTATIONS["gne_fs_write"]["destructiveHint"])
        self.assertTrue(TOOL_ANNOTATIONS["gne_process_kill"]["destructiveHint"])
        self.assertFalse(TOOL_ANNOTATIONS["gne_process_kill"]["idempotentHint"])

    def test_06_process_list_default_fast(self) -> None:
        import inspect
        import time
        from gne import proc

        sig = inspect.signature(proc.list_processes)
        self.assertFalse(sig.parameters["include_cmdline"].default)
        t0 = time.monotonic()
        res = proc.list_processes(limit=50)
        elapsed = time.monotonic() - t0
        self.assertTrue(res.get("ok"))
        self.assertLess(elapsed, 0.5)

    def test_08_error_normalization_no_path_leak(self) -> None:
        from gne import dispatch

        exc = FileNotFoundError(r"C:\Users\Secret\file.txt not found")
        payload = dispatch.normalize_error(exc)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "not_found")
        self.assertFalse(payload["retryable"])
        self.assertNotIn(r"C:\Users\Secret", payload["detail"])
        self.assertIn("<path>", payload["detail"])

        class OfflineHydrationError(OSError):
            pass

        off = dispatch.normalize_error(OfflineHydrationError("C:/Users/Secret/a.txt"))
        self.assertEqual(off["error"], "offline_hydration")
        self.assertNotIn("C:/Users/Secret", off["detail"])

        unk = dispatch.invoke("nonexistent_gne_tool")
        self.assertFalse(unk["ok"])
        self.assertEqual(unk["error"], "unknown_tool")

    def test_09_task_provenance_cleanup(self) -> None:
        from gne import search, terminal

        s1 = search.SearchSession(
            search_id="prov-s1", root=".", query="a", rg_path="rg", argv=["rg"],
            max_results=10, context_lines=0, timeout_seconds=5.0,
            owner_agent="agent-a", run_id="run-1", task_id="task-1",
        )
        s2 = search.SearchSession(
            search_id="prov-s2", root=".", query="b", rg_path="rg", argv=["rg"],
            max_results=10, context_lines=0, timeout_seconds=5.0,
            owner_agent="agent-b", run_id="run-1", task_id="task-2",
        )
        mgr = search._get_manager()
        mgr.register(s1)
        mgr.register(s2)
        res = search.stop_searches_for_task(task_id="task-1")
        self.assertEqual(res["search_ids"], ["prov-s1"])
        self.assertEqual(s1.status, "stopped")
        self.assertEqual(s2.status, "pending")
        s2.stop()

        term_res = terminal.terminate_sessions_for_task(task_id="nonexistent-task")
        self.assertTrue(term_res["ok"])
        self.assertEqual(term_res["terminated_count"], 0)

    def test_10_adapter_request_context_provider(self) -> None:
        import asyncio
        import json
        from gne import dispatch, terminal
        from gne.fastmcp_adapter import register_gne_tools

        try:
            from fastmcp import FastMCP
        except ImportError:
            from mcp.server.fastmcp import FastMCP  # type: ignore[no-redef]

        mcp = FastMCP("gne-prov-smoke")
        register_gne_tools(
            mcp,
            request_context_provider=lambda: {
                "actor": "trusted-agent-1",
                "owner_agent": "trusted-agent-1",
                "run_id": "run-prov-1",
                "task_id": "task-prov-1",
            },
        )
        raw = asyncio.run(
            mcp.call_tool(
                "gne_term_start",
                {"executable": sys.executable, "argv": ["-c", "import time; time.sleep(0.1)"]},
            )
        )
        # FastMCP 4.2.9 returns ToolResult(.content) or (content_list, structured_dict); mcp.server.fastmcp returns list[TextContent]
        if hasattr(raw, "structured_content") and isinstance(raw.structured_content, dict):
            res = raw.structured_content
        elif isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
            res = raw[1]
        else:
            content = raw.content if hasattr(raw, "content") else raw
            res = json.loads(content[0].text)
        self.assertTrue(res.get("ok"), res)
        sid = res["session_id"]
        listed = terminal.list_sessions()["sessions"]
        match = [s for s in listed if s["session_id"] == sid]
        self.assertEqual(len(match), 1)
        self.assertEqual(match[0]["owner_agent"], "trusted-agent-1")
        self.assertEqual(match[0]["task_id"], "task-prov-1")
        clean = dispatch.cleanup_task_resources(task_id="task-prov-1")
        self.assertTrue(clean["ok"])
        self.assertIn(sid, clean["terminals"]["session_ids"])

    def test_11_trusted_run_id_overrides_forged_caller_run_id(self) -> None:
        import tempfile
        from gne import dispatch, terminal

        with tempfile.TemporaryDirectory() as tmp:
            target = str(Path(tmp) / "prov.txt")
            with dispatch.request_context(
                actor="trusted-actor",
                owner_agent="trusted-owner",
                run_id="trusted-run-99",
                task_id="trusted-task-99",
            ):
                res = dispatch.invoke(
                    "gne_fs_write",
                    {"path": target, "content": "hello", "actor": "forged-actor", "run_id": "forged"},
                )
                self.assertTrue(res.get("ok"), res)
                self.assertEqual(res.get("run_id"), "trusted-run-99")

                tres = dispatch.invoke(
                    "gne_term_start",
                    {
                        "executable": sys.executable,
                        "argv": ["-c", "import time; time.sleep(0.1)"],
                        "owner_agent": "forged-owner",
                        "task_id": "forged-task",
                        "run_id": "forged-run",
                    },
                )
                self.assertTrue(tres.get("ok"), tres)
                sid = tres["session_id"]
                listed = [s for s in terminal.list_sessions()["sessions"] if s["session_id"] == sid]
                self.assertEqual(listed[0]["owner_agent"], "trusted-owner")
                self.assertEqual(listed[0]["task_id"], "trusted-task-99")
                self.assertEqual(listed[0]["run_id"], "trusted-run-99")
                dispatch.cleanup_task_resources(task_id="trusted-task-99")


if __name__ == "__main__":
    unittest.main()
