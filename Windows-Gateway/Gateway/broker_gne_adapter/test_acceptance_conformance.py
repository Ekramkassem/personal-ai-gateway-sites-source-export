from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(_GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_DIR))

from broker_gne_adapter.contract import BrokerAdapterError, TrustedPrincipal  # noqa: E402
from broker_gne_adapter.gw_call_adapter import (  # noqa: E402
    MAX_INLINE_RESULT_BYTES,
    PEER_ALLOWED_GNE_TOOLS,
    DefaultGnePolicyGuard,
    GwCallGneAdapter,
)
from broker_gne_adapter.test_broker_gne_adapter import InMemoryBrokerStub  # noqa: E402
import gne.diagnostics as gne_diag  # noqa: E402
import gne.dispatch as gne_dispatch  # noqa: E402
import gne.fs as gne_fs  # noqa: E402


class AcceptanceConformanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root_dir = Path(self._tmp.name).resolve()
        (self.root_dir / "src").mkdir(parents=True, exist_ok=True)
        (self.root_dir / "src" / "python_utils.py").write_text("x = 1\n", encoding="utf-8")

        self.broker = InMemoryBrokerStub()
        self.policy = DefaultGnePolicyGuard({
            "root_ws": {"path": str(self.root_dir), "access": "rw", "terminal": False, "only": []},
        })
        self._peer_bindings = {
            "prin_" + ("a" * 32): {"profile_id": "chatgpt1", "allowed_roots": {"root_ws": {"access": "rw", "terminal": False}}},
            "prin_" + ("b" * 32): {"profile_id": "gemini", "allowed_roots": {"root_ws": {"access": "rw", "terminal": False}}},
        }
        self.adapter = GwCallGneAdapter(self.broker, policy_guard=self.policy, principal_bindings=self._peer_bindings)
        self.peer_chatgpt = TrustedPrincipal(principal_id="prin_" + ("a" * 32), role="peer", agent_id="chatgpt")
        self.peer_gemini = TrustedPrincipal(principal_id="prin_" + ("b" * 32), role="peer", agent_id="gemini")
        self.owner_gemini = TrustedPrincipal(principal_id="u_owner", role="owner", agent_id="gemini")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_table_driven_peer_allowed_tools_and_root_not_cwd_binding(self) -> None:
        matrix = [
            ("gne_host_capabilities", {}),
            ("gne_fs_stat", {"path": "src/python_utils.py"}),
            ("gne_fs_read", {"path": "src/python_utils.py"}),
            ("gne_fs_read_multi", {"paths": ["src/python_utils.py"]}),
            ("gne_fs_list", {"path": "src", "include_hidden": False, "follow_symlinks": False}),
            ("gne_coding_project_discover", {"project_root": "src", "max_files": 10}),
            ("gne_coding_task_classify", {"description": "smoke test"}),
            ("gne_coding_plan_build", {"description": "smoke test", "project_name": "sample"}),
            ("gne_coding_session_status", {"session_id": "1" * 32}),
        ]
        self.assertEqual({op for op, _ in matrix}, set(PEER_ALLOWED_GNE_TOOLS))

        for op, args in matrix:
            sanitized = self.policy.authorize(self.peer_gemini, root_id="root_ws", operation=op, args=args)
            if "path" in args:
                self.assertTrue(Path(sanitized["path"]).is_absolute())
                self.assertTrue(Path(sanitized["path"]).is_relative_to(self.root_dir))
            if "paths" in args:
                self.assertTrue(Path(sanitized["paths"][0]).is_relative_to(self.root_dir))
            if "project_root" in args:
                self.assertTrue(Path(sanitized["project_root"]).is_absolute())
                self.assertTrue(Path(sanitized["project_root"]).is_relative_to(self.root_dir))

    def test_real_gne_dispatch_receives_sanitized_abs_path_and_denial_blocks_invoke(self) -> None:
        observed: list[tuple[str, dict[str, str | None]]] = []

        def _fake_stat(path: str) -> dict[str, object]:
            observed.append((path, gne_dispatch.get_request_context()))
            return {"ok": True, "path": path}

        orig_stat = gne_fs.get_file_info
        gne_fs.get_file_info = _fake_stat
        try:
            q = self.adapter.handle_gw_call(
                self.peer_chatgpt,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": "src/python_utils.py"},
                    "idempotency_key": "acc-stat-1",
                    "correlation_id": "corr-acc-1",
                    "target_agent": "gemini",
                },
                trusted_root_id="root_ws",
            )
            claimed = self.broker.claim_task(self.peer_gemini, q["task_id"])
            done = self.adapter.handle_gw_call(
                self.peer_gemini,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": "src/python_utils.py"},
                    "idempotency_key": "acc-stat-1",
                    "correlation_id": "corr-acc-1",
                    "target_agent": "chatgpt",
                },
                execute_now=True,
                task_id=q["task_id"],
                lease_id=claimed["lease"]["lease_id"],
                trusted_root_id="root_ws",
            )
            self.assertEqual(done["status"], "completed")
            self.assertEqual(len(observed), 1)
            self.assertEqual(observed[0][0], str((self.root_dir / "src" / "python_utils.py").resolve()))
            self.assertEqual(observed[0][1]["actor"], self.peer_gemini.principal_id)
            self.assertEqual(observed[0][1]["task_id"], q["task_id"])

            # Policy denial must prevent invocation
            with self.assertRaises(BrokerAdapterError):
                self.adapter.handle_gw_call(
                    self.peer_gemini,
                    {
                        "operation": "gne_fs_stat",
                        "arguments": {"path": "secret.dpapi"},
                        "idempotency_key": "acc-deny-1",
                        "correlation_id": "corr-acc-2",
                    },
                    trusted_root_id="root_ws",
                )
            self.assertEqual(len(observed), 1)
        finally:
            gne_fs.get_file_info = orig_stat

    def test_benign_python_utils_write_allowed_for_owner_and_payload_mismatch_rejected(self) -> None:
        sanitized = self.policy.authorize(
            self.owner_gemini,
            root_id="root_ws",
            operation="gne_fs_write",
            args={"path": "src/python_utils.py", "content": "x = 2\n"},
        )
        self.assertEqual(sanitized["path"], str((self.root_dir / "src" / "python_utils.py").resolve()))

        q = self.adapter.handle_gw_call(
            self.peer_chatgpt,
            {
                "operation": "gne_fs_stat",
                "arguments": {"path": "src/python_utils.py"},
                "idempotency_key": "acc-pm-1",
                "correlation_id": "corr-pm-1",
                "target_agent": "gemini",
            },
            trusted_root_id="root_ws",
        )
        claimed = self.broker.claim_task(self.peer_gemini, q["task_id"])
        with self.assertRaises(BrokerAdapterError) as ctx_pm:
            self.adapter.handle_gw_call(
                self.peer_gemini,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": "src/other.py"},
                    "idempotency_key": "acc-pm-1",
                    "correlation_id": "corr-pm-1",
                },
                execute_now=True,
                task_id=q["task_id"],
                lease_id=claimed["lease"]["lease_id"],
                trusted_root_id="root_ws",
            )
        self.assertEqual(ctx_pm.exception.code, "PAYLOAD_MISMATCH")

    def test_spill_oserror_transitions_to_failed(self) -> None:
        class _FailSpill:
            def spill(self, task_id: str, payload_bytes: bytes, *, content_type: str = "application/json"):
                raise OSError("disk full")

        orig_probe = gne_diag.probe_host
        gne_diag.probe_host = lambda: {"blob": "x" * (MAX_INLINE_RESULT_BYTES + 100)}
        try:
            sp_adapter = GwCallGneAdapter(self.broker, policy_guard=self.policy, spill_port=_FailSpill(), principal_bindings=self._peer_bindings)
            q = sp_adapter.handle_gw_call(
                self.peer_chatgpt,
                {
                    "operation": "gne_host_capabilities",
                    "arguments": {},
                    "idempotency_key": "acc-sp-err",
                    "correlation_id": "corr-sp-err",
                    "target_agent": "gemini",
                },
                trusted_root_id="root_ws",
            )
            claimed = self.broker.claim_task(self.peer_gemini, q["task_id"])
            res = sp_adapter.handle_gw_call(
                self.peer_gemini,
                {
                    "operation": "gne_host_capabilities",
                    "arguments": {},
                    "idempotency_key": "acc-sp-err",
                    "correlation_id": "corr-sp-err",
                },
                execute_now=True,
                task_id=q["task_id"],
                lease_id=claimed["lease"]["lease_id"],
                trusted_root_id="root_ws",
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["error_envelope"]["code"], "SPILL_FAILED")
            self.assertEqual(self.broker.get_task(q["task_id"])["state"], "failed")
        finally:
            gne_diag.probe_host = orig_probe


if __name__ == "__main__":
    unittest.main()
