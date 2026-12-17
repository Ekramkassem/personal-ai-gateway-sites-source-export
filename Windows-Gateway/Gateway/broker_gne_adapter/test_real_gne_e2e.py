from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(_GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_DIR))

from broker_gne_adapter.contract import BrokerAdapterError, TrustedPrincipal  # noqa: E402
from broker_gne_adapter.gw_call_adapter import DefaultGnePolicyGuard, GwCallGneAdapter  # noqa: E402
from broker_gne_adapter.test_broker_gne_adapter import InMemoryBrokerStub  # noqa: E402
import gne.fs as gne_fs  # noqa: E402
import gne.proc as gne_proc  # noqa: E402


class RealGneEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_root = tempfile.TemporaryDirectory()
        self._tmp_out = tempfile.TemporaryDirectory()
        self.root_dir = Path(self._tmp_root.name).resolve()
        self.outside_dir = Path(self._tmp_out.name).resolve()

        (self.root_dir / "hello.txt").write_text("line1\nline2\n", encoding="utf-8")
        (self.root_dir / "second.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        (self.outside_dir / "outside.txt").write_text("outside_secret\n", encoding="utf-8")

        self.broker = InMemoryBrokerStub()
        self.policy = DefaultGnePolicyGuard({
            "root_ws": {"path": str(self.root_dir), "access": "r", "terminal": False, "only": []},
        })
        _bindings = {
            "prin_" + ("a" * 32): {"profile_id": "chatgpt1", "allowed_roots": {"root_ws": {"access": "r", "terminal": False}}},
            "prin_" + ("b" * 32): {"profile_id": "gemini", "allowed_roots": {"root_ws": {"access": "r", "terminal": False}}},
        }
        self.adapter = GwCallGneAdapter(self.broker, policy_guard=self.policy, principal_bindings=_bindings)
        self.peer_chatgpt = TrustedPrincipal(principal_id="prin_" + ("a" * 32), role="peer", agent_id="chatgpt")
        self.peer_gemini = TrustedPrincipal(principal_id="prin_" + ("b" * 32), role="peer", agent_id="gemini")

    def tearDown(self) -> None:
        self._tmp_root.cleanup()
        self._tmp_out.cleanup()

    def _enqueue_and_claim(self, operation: str, arguments: dict, idem: str) -> tuple[str, str]:
        q = self.adapter.handle_gw_call(
            self.peer_chatgpt,
            {
                "operation": operation,
                "arguments": arguments,
                "idempotency_key": idem,
                "correlation_id": f"corr-{idem}",
                "target_agent": "gemini",
            },
            trusted_root_id="root_ws",
        )
        claimed = self.broker.claim_task(self.peer_gemini, q["task_id"])
        return q["task_id"], claimed["lease"]["lease_id"]

    def test_real_gne_fs_read_and_read_multi_succeed_inside_root(self) -> None:
        tid1, lid1 = self._enqueue_and_claim("gne_fs_read", {"path": "hello.txt"}, "e2e-read-1")
        res1 = self.adapter.handle_gw_call(
            self.peer_gemini,
            {"operation": "gne_fs_read", "arguments": {"path": "hello.txt"}},
            execute_now=True,
            task_id=tid1,
            lease_id=lid1,
            trusted_root_id="root_ws",
        )
        self.assertEqual(res1["status"], "completed")
        self.assertIn("line1", res1["result_envelope"]["content"])

        tid2, lid2 = self._enqueue_and_claim("gne_fs_read_multi", {"paths": ["hello.txt", "second.txt"]}, "e2e-multi-1")
        res2 = self.adapter.handle_gw_call(
            self.peer_gemini,
            {"operation": "gne_fs_read_multi", "arguments": {"paths": ["hello.txt", "second.txt"]}},
            execute_now=True,
            task_id=tid2,
            lease_id=lid2,
            trusted_root_id="root_ws",
        )
        self.assertEqual(res2["status"], "completed")
        self.assertEqual(res2["result_envelope"]["succeeded"], 2)

    def test_real_handler_not_called_on_multi_file_bypass_attempts(self) -> None:
        calls: list[object] = []
        orig_multi = gne_fs.read_multiple_files

        def _spy_multi(*args, **kwargs):
            calls.append((args, kwargs))
            return orig_multi(*args, **kwargs)

        gne_fs.read_multiple_files = _spy_multi
        try:
            for idx, bad_paths in enumerate((
                {str(self.outside_dir / "outside.txt"): "x"},
                (p for p in ["hello.txt"]),
                ("hello.txt", "../outside.txt"),
            )):
                with self.assertRaises(BrokerAdapterError):
                    self.adapter.handle_gw_call(
                        self.peer_chatgpt,
                        {
                            "operation": "gne_fs_read_multi",
                            "arguments": {"paths": bad_paths},
                            "idempotency_key": f"e2e-bypass-{idx}",
                            "correlation_id": "corr-bypass",
                        },
                        trusted_root_id="root_ws",
                    )
            self.assertEqual(calls, [])
        finally:
            gne_fs.read_multiple_files = orig_multi

    def test_forbidden_peer_process_kill_never_reaches_handler(self) -> None:
        kill_calls: list[object] = []
        orig_kill = gne_proc.kill_process
        gne_proc.kill_process = lambda *a, **kw: (kill_calls.append((a, kw)) or {})
        try:
            with self.assertRaises(BrokerAdapterError) as ctx_outer:
                self.adapter.handle_gw_call(
                    self.peer_chatgpt,
                    {
                        "operation": "gne_process_kill",
                        "arguments": {"pid": 999999, "create_time": 1.0},
                        "idempotency_key": "e2e-kill-outer",
                        "correlation_id": "corr-kill",
                    },
                    trusted_root_id="root_ws",
                )
            self.assertEqual(ctx_outer.exception.code, "CAPABILITY_FORBIDDEN")

            with self.assertRaises(BrokerAdapterError) as ctx_core:
                self.adapter.core.execute_with_lease(
                    self.peer_gemini,
                    task_id="a" * 32,
                    lease_id="l" * 32,
                    tool_name="gne_process_kill",
                    args={"pid": 999999, "create_time": 1.0},
                    trusted_root_id="root_ws",
                )
            self.assertEqual(ctx_core.exception.code, "CAPABILITY_FORBIDDEN")
            self.assertEqual(kill_calls, [])
        finally:
            gne_proc.kill_process = orig_kill


if __name__ == "__main__":
    unittest.main()
