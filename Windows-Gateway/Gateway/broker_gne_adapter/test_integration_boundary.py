from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(_GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_DIR))

from broker_gne_adapter import (  # noqa: E402
    BrokerAdapterError,
    GneBrokerAdapter,
    TrustedPrincipal,
    register_broker_gne_tools,
)
from broker_gne_adapter.gw_call_adapter import DefaultGnePolicyGuard, GwCallGneAdapter  # noqa: E402
from broker_gne_adapter.test_broker_gne_adapter import InMemoryBrokerStub, _FakeFastMCP  # noqa: E402


class IntegrationBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.broker = InMemoryBrokerStub()
        self.peer = TrustedPrincipal(principal_id="u_peer", role="peer", agent_id="gemini")
        from unittest.mock import patch
        from broker_gne_adapter.capability_registry import CapabilityRegistry, PrincipalGrantBinding
        _reg = CapabilityRegistry(
            principal_bindings={
                "u_peer": PrincipalGrantBinding(
                    profile_id="gemini",
                    allowed_roots={"root_ws": {"access": "r", "terminal": False}},
                ),
                "u_cg": PrincipalGrantBinding(
                    profile_id="chatgpt1",
                    allowed_roots={"root_ws": {"access": "r", "terminal": False}},
                ),
            }
        )
        _patcher = patch("broker_gne_adapter.adapter.CapabilityRegistry", return_value=_reg)
        _patcher.start()
        self.addCleanup(_patcher.stop)
        _gw_patcher = patch("broker_gne_adapter.gw_call_adapter.CapabilityRegistry", return_value=_reg)
        _gw_patcher.start()
        self.addCleanup(_gw_patcher.stop)

    def test_raw_fastmcp_registration_disabled(self) -> None:
        adapter = GneBrokerAdapter(self.broker, policy_guard=DefaultGnePolicyGuard({}))
        with self.assertRaises(BrokerAdapterError) as ctx:
            register_broker_gne_tools(_FakeFastMCP(), adapter)
        self.assertEqual(ctx.exception.code, "RAW_FASTMCP_UNSUPPORTED")

    def test_unguarded_direct_execution_fails_closed(self) -> None:
        from broker_gne_adapter.capability_registry import CapabilityRegistry, PrincipalGrantBinding
        reg = CapabilityRegistry(
            principal_bindings={
                "u_peer": PrincipalGrantBinding(
                    profile_id="gemini",
                    allowed_roots={"root_ws": {"access": "r", "terminal": False}},
                )
            }
        )
        unguarded = GneBrokerAdapter(self.broker, policy_guard=None, capability_registry=reg)
        with self.assertRaises(BrokerAdapterError) as ctx:
            unguarded.execute_with_lease(
                self.peer,
                task_id="a" * 32,
                lease_id="l" * 32,
                tool_name="gne_host_capabilities",
                args={},
                trusted_root_id="root_ws",
            )
        self.assertEqual(ctx.exception.code, "POLICY_GUARD_MISSING")

    def test_peer_cannot_invoke_owner_only_tools_via_gw_call(self) -> None:
        gw = GwCallGneAdapter(
            self.broker,
            policy_guard=DefaultGnePolicyGuard({"root_ws": {"path": ".", "access": "rw", "terminal": True, "only": []}}),
        )
        for owner_op in ("gne_fs_write", "gne_term_start", "gne_process_kill"):
            with self.assertRaises(BrokerAdapterError) as ctx:
                gw.handle_gw_call(
                    self.peer,
                    {
                        "operation": owner_op,
                        "arguments": {},
                        "idempotency_key": f"ib-{owner_op}",
                        "correlation_id": "corr-ib",
                    },
                    trusted_root_id="root_ws",
                )
            self.assertEqual(ctx.exception.code, "CAPABILITY_FORBIDDEN")

    def test_multi_file_iterable_bypasses_rejected_and_valid_shapes_rewritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "ok.txt").write_text("ok", encoding="utf-8")
            guard = DefaultGnePolicyGuard({"root_ws": {"path": str(root), "access": "r", "terminal": False, "only": []}})

            # Ambiguous/smuggled iterables must fail closed
            for bad_paths in (
                {"../outside.txt": "x"},
                (p for p in ["ok.txt"]),
                {"ok.txt"},
                "ok.txt",
            ):
                with self.assertRaises(BrokerAdapterError) as ctx:
                    guard.authorize(self.peer, root_id="root_ws", operation="gne_fs_read_multi", args={"paths": bad_paths})
                self.assertEqual(ctx.exception.code, "INVALID_PATHS_TYPE")

            with self.assertRaises(BrokerAdapterError) as ctx_dict:
                guard.authorize(
                    self.peer,
                    root_id="root_ws",
                    operation="gne_fs_read_multi",
                    args={"paths": [{"path": "../outside.txt"}]},
                )
            self.assertEqual(ctx_dict.exception.code, "INVALID_PATH")

            # Valid list/tuple with str and dict{"path": ...} are rewritten to root-bound abs paths
            sanitized = guard.authorize(
                self.peer,
                root_id="root_ws",
                operation="gne_fs_read_multi",
                args={"paths": ("ok.txt", {"path": "ok.txt", "offset": 0})},
            )
            expected = str((root / "ok.txt").resolve())
            self.assertEqual(sanitized["paths"][0], expected)
            self.assertEqual(sanitized["paths"][1]["path"], expected)

    def test_direct_core_execute_with_lease_blocks_owner_only_tools_for_peer(self) -> None:
        invoked: list[str] = []
        guard = DefaultGnePolicyGuard({"root_ws": {"path": ".", "access": "rw", "terminal": True, "only": []}})
        core = GneBrokerAdapter(self.broker, policy_guard=guard)
        core.gne.invoke_tool = lambda t, a, c: (invoked.append(t) or {})
        for op in ("gne_process_kill", "gne_term_start", "gne_fs_write", "gne_search_start"):
            with self.assertRaises(BrokerAdapterError) as ctx:
                core.execute_with_lease(
                    self.peer,
                    task_id="a" * 32,
                    lease_id="l" * 32,
                    tool_name=op,
                    args={},
                    trusted_root_id="root_ws",
                )
            self.assertEqual(ctx.exception.code, "CAPABILITY_FORBIDDEN")
        self.assertEqual(invoked, [])

    def test_symlink_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_root, tempfile.TemporaryDirectory() as tmp_out:
            root = Path(tmp_root).resolve()
            outside = Path(tmp_out).resolve() / "secret.txt"
            outside.write_text("secret", encoding="utf-8")
            link = root / "escape.txt"
            try:
                os.symlink(outside, link)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"Symlink creation not permitted on this host: {exc}")
            guard = DefaultGnePolicyGuard({"root_ws": {"path": str(root), "access": "r", "terminal": False, "only": []}})
            with self.assertRaises(BrokerAdapterError) as ctx:
                guard.authorize(self.peer, root_id="root_ws", operation="gne_fs_read", args={"path": "escape.txt"})
            self.assertEqual(ctx.exception.code, "PATH_ESCAPE_DENIED")

    def test_windows_junction_and_nested_junction_escape_rejected(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction test requires nt platform.")
        with tempfile.TemporaryDirectory() as tmp_root, tempfile.TemporaryDirectory() as tmp_out:
            root = Path(tmp_root).resolve()
            outside = Path(tmp_out).resolve()
            (outside / "outside_note.txt").write_text("outside", encoding="utf-8")
            junction = root / "junc_dir"
            res = subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(junction), str(outside)],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {res.stderr.strip() or res.stdout.strip()}")
            try:
                guard = DefaultGnePolicyGuard({"root_ws": {"path": str(root), "access": "r", "terminal": False, "only": []}})
                invoked: list[str] = []
                gw = GwCallGneAdapter(self.broker, policy_guard=guard)
                gw.core.gne.invoke_tool = lambda t, a, c: (invoked.append(t) or {})

                for bad_rel in ("junc_dir", "junc_dir/outside_note.txt"):
                    with self.assertRaises(BrokerAdapterError) as ctx:
                        gw.handle_gw_call(
                            self.peer,
                            {
                                "operation": "gne_fs_stat",
                                "arguments": {"path": bad_rel},
                                "idempotency_key": f"ib-junc-{bad_rel.replace('/', '-')}",
                                "correlation_id": "corr-junc",
                            },
                            trusted_root_id="root_ws",
                        )
                    self.assertEqual(ctx.exception.code, "PATH_ESCAPE_DENIED")
                self.assertEqual(invoked, [])
            finally:
                if junction.exists():
                    subprocess.run(["cmd.exe", "/c", "rmdir", str(junction)], capture_output=True)

    def test_reparse_backed_root_rejected(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction test requires nt platform.")
        with tempfile.TemporaryDirectory() as tmp_base, tempfile.TemporaryDirectory() as tmp_target:
            junc_root = Path(tmp_base) / "junc_root"
            res = subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(junc_root), str(tmp_target)],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {res.stderr.strip() or res.stdout.strip()}")
            try:
                guard = DefaultGnePolicyGuard({"root_ws": {"path": str(junc_root), "access": "r", "terminal": False, "only": []}})
                with self.assertRaises(BrokerAdapterError) as ctx:
                    guard.authorize(self.peer, root_id="root_ws", operation="gne_host_capabilities", args={})
                self.assertEqual(ctx.exception.code, "PATH_ESCAPE_DENIED")
            finally:
                if junc_root.exists():
                    subprocess.run(["cmd.exe", "/c", "rmdir", str(junc_root)], capture_output=True)

    def test_multi_path_none_and_non_str_mapping_path_rejected(self) -> None:
        guard = DefaultGnePolicyGuard({"root_ws": {"path": ".", "access": "r", "terminal": False, "only": []}})
        with self.assertRaises(BrokerAdapterError) as ctx_none:
            guard.authorize(self.peer, root_id="root_ws", operation="gne_fs_read_multi", args={"paths": None})
        self.assertEqual(ctx_none.exception.code, "INVALID_PATHS_TYPE")

        with self.assertRaises(BrokerAdapterError) as ctx_int:
            guard.authorize(self.peer, root_id="root_ws", operation="gne_fs_read_multi", args={"paths": [{"path": 123}]})
        self.assertEqual(ctx_int.exception.code, "INVALID_PATHS_ITEM")

    def test_direct_core_forged_run_id_rejected(self) -> None:
        guard = DefaultGnePolicyGuard({"root_ws": {"path": ".", "access": "r", "terminal": False, "only": []}})
        core = GneBrokerAdapter(self.broker, policy_guard=guard)
        with self.assertRaises(BrokerAdapterError) as ctx:
            core.execute_with_lease(
                self.peer,
                task_id="a" * 32,
                lease_id="l" * 32,
                tool_name="gne_host_capabilities",
                args={"run_id": "forged"},
                trusted_root_id="root_ws",
            )
        self.assertEqual(ctx.exception.code, "FORGED_IDENTITY_OVERRIDE")

    def test_ok_false_from_gne_triggers_fail_task_not_completed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            guard = DefaultGnePolicyGuard({"root_ws": {"path": str(root), "access": "r", "terminal": False, "only": []}})
            gw = GwCallGneAdapter(self.broker, policy_guard=guard)
            gw.core.gne.invoke_tool = lambda t, a, c: {"ok": False, "error": "not_found", "detail": "missing"}
            q = gw.handle_gw_call(
                self.peer,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": "missing.txt"},
                    "idempotency_key": "ib-ok-false",
                    "correlation_id": "corr-ok-false",
                    "target_agent": "chatgpt",
                },
                trusted_root_id="root_ws",
            )
            peer_cg = TrustedPrincipal(principal_id="u_cg", role="peer", agent_id="chatgpt")
            claimed = self.broker.claim_task(peer_cg, q["task_id"])
            res = gw.handle_gw_call(
                peer_cg,
                {"operation": "gne_fs_stat", "arguments": {"path": "missing.txt"}},
                execute_now=True,
                task_id=q["task_id"],
                lease_id=claimed["lease"]["lease_id"],
                trusted_root_id="root_ws",
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(self.broker.get_task(q["task_id"])["state"], "failed")

    def test_peer_output_sanitization_strips_symlink_target_and_relativizes(self) -> None:
        from broker_gne_adapter.gw_call_adapter import _sanitize_peer_fs_output

        root = Path(".").resolve()
        sanitized = _sanitize_peer_fs_output(
            {"path": str(root / "src" / "a.py"), "symlink_target": "/etc/passwd", "is_symlink": False},
            root,
        )
        self.assertEqual(sanitized["path"], "src/a.py")
        self.assertNotIn("symlink_target", sanitized)

        with self.assertRaises(BrokerAdapterError) as ctx:
            _sanitize_peer_fs_output({"path": "x", "is_reparse": True}, root)
        self.assertEqual(ctx.exception.code, "PATH_ESCAPE_DENIED")


if __name__ == "__main__":
    unittest.main()
