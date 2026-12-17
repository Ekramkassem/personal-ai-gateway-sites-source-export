from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(_GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_DIR))

from broker_gne_adapter.adapter import canonical_json, compute_request_sha256  # noqa: E402
from broker_gne_adapter.contract import BrokerAdapterError, TrustedPrincipal  # noqa: E402
from broker_gne_adapter.gw_call_adapter import DefaultGnePolicyGuard, GwCallGneAdapter  # noqa: E402
from broker_gne_adapter.http_bridge import (  # noqa: E402
    HttpBridgeBrokerPort,
    derive_bridge_principal_id,
    normalize_broker_task_dto,
)


class HttpBridgeContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.owner_principal = TrustedPrincipal(principal_id="u_gemini", role="owner", agent_id="gemini")
        self.peer_principal = TrustedPrincipal(principal_id="u_gemini", role="peer", agent_id="gemini")
        self.chatgpt_peer = TrustedPrincipal(principal_id=derive_bridge_principal_id("k"), role="peer", agent_id="chatgpt")

    def test_auth_clamped_to_peer_and_secret_columns_stripped(self) -> None:
        seen: list[dict] = []

        def _fake_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
            req = json.loads(body.decode("utf-8"))
            seen.append(req)
            return 200, json.dumps({
                "ok": True,
                "result": {
                    "task_id": "a" * 32,
                    "correlation_id": "corr-1",
                    "state": "claimed",
                    "last_mutation_token": "SECRET_MUTATION_TOKEN",
                    "authenticated_principal_json": "{\"secret\":1}",
                    "lease": {"lease_token": "b" * 32, "owner_agent": "gemini", "owner_principal_id": "u_gemini"},
                    "artifacts": [{"name": "out/a.txt", "sha256": "c" * 64, "size_bytes": 5}],
                },
            }).encode("utf-8")

        port = HttpBridgeBrokerPort("https://bridge.local/bridge", bridge_key="k", transport=_fake_transport)
        # Even if caller passes role="owner" and agent_id="gemini", bridge forces ChatGPT peer identity
        task = port.get_task("a" * 32)
        self.assertEqual(seen[0]["action"], "broker_rpc")
        self.assertEqual(seen[0]["auth"]["role"], "peer")
        self.assertEqual(seen[0]["auth"]["agent_id"], "chatgpt")
        self.assertEqual(seen[0]["auth"]["auth_method"], "bridge_peer_relay")
        self.assertEqual(seen[0]["auth"]["principal_id"], derive_bridge_principal_id("k"))
        self.assertTrue(seen[0]["auth"]["principal_id"].startswith("prin_"))
        self.assertEqual(len(seen[0]["auth"]["principal_id"]), 37)
        self.assertNotIn("last_mutation_token", task)
        self.assertNotIn("authenticated_principal_json", task)
        self.assertIsNone(task.get("requester_principal_id"))
        self.assertEqual(task["lease"]["lease_id"], "b" * 32)
        self.assertEqual(task["artifacts"][0]["path"], "out/a.txt")

    def test_bridge_principal_derivation_matches_worker_v3_vector(self) -> None:
        self.assertEqual(derive_bridge_principal_id("b" * 64), "prin_644aa72bbe668be2543f49fd8e9d768c")

    def test_canonical_json_byte_for_byte_parity_and_timeout_error(self) -> None:
        obj = {"instructions": "stat", "context": {"b": 2, "a": "é"}}
        self.assertEqual(canonical_json(obj), '{"context":{"a":"\\u00e9","b":2},"instructions":"stat"}')

        def _err_transport(url, headers, body, timeout):
            return 504, json.dumps({"ok": False, "error": {"code": "GATEWAY_TIMEOUT", "message": "timed out"}}).encode("utf-8")

        port = HttpBridgeBrokerPort("https://bridge.local/bridge", bridge_key="k", transport=_err_transport)
        with self.assertRaises(BrokerAdapterError) as ctx:
            port.get_task("a" * 32)
        self.assertEqual(ctx.exception.code, "GATEWAY_TIMEOUT")

    def test_end_to_end_gw_call_through_http_bridge_in_temp_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "hello.txt").write_text("hi", encoding="utf-8")
            task_id = "d" * 32
            lease_token = "e" * 32
            expected_payload = {"operation": "gne_fs_stat", "arguments": {"path": "hello.txt"}}
            req_sha = compute_request_sha256({
                "target_agent": "chatgpt",
                "instructions": "gw_call:gne_fs_stat",
                "context": {"payload": expected_payload},
                "parent_task_id": None,
                "max_hops": 4,
                "artifacts": [],
            })
            state = {"status": "claimed"}

            def _worker_transport(url, headers, body, timeout):
                req = json.loads(body.decode("utf-8"))
                m = req["method"]
                if m == "startRunning":
                    state["status"] = "running"
                elif m == "submitResult":
                    state["status"] = "completed"
                return 200, json.dumps({
                    "ok": True,
                    "result": {
                        "task_id": task_id,
                        "correlation_id": "corr-e2e",
                        "state": state["status"],
                        "request_sha256": req_sha,
                        "target_agent": "chatgpt",
                        "instructions": "gw_call:gne_fs_stat",
                        "payload": expected_payload,
                        "parent_task_id": None,
                        "max_hops": 4,
                        "artifacts": [],
                        "lease": {"lease_token": lease_token, "owner_agent": "chatgpt", "owner_principal_id": derive_bridge_principal_id("k")},
                        "result_envelope": req["params"].get("payload") if m == "submitResult" else None,
                    },
                }).encode("utf-8")

            port = HttpBridgeBrokerPort("https://bridge.local/bridge", bridge_key="k", transport=_worker_transport)
            guard = DefaultGnePolicyGuard({"root_ws": {"path": str(root), "access": "r", "terminal": False, "only": []}})
            gw = GwCallGneAdapter(
                port,
                policy_guard=guard,
                principal_bindings={
                    self.chatgpt_peer.principal_id: {
                        "profile_id": "chatgpt1",
                        "allowed_roots": {"root_ws": {"access": "r", "terminal": False}},
                    }
                },
            )
            res = gw.handle_gw_call(
                self.chatgpt_peer,
                {"operation": "gne_fs_stat", "arguments": {"path": "hello.txt"}},
                execute_now=True,
                task_id=task_id,
                lease_id=lease_token,
                trusted_root_id="root_ws",
            )
            self.assertEqual(res["status"], "completed")
            self.assertTrue(res["result_envelope"]["exists"])

    def test_bearer_header_flat_d1_lease_create_unwrap_and_all_9_rpc_methods(self) -> None:
        seen_headers: list[dict[str, str]] = []
        seen_methods: list[str] = []

        def _rpc_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
            seen_headers.append(headers)
            req = json.loads(body.decode("utf-8"))
            seen_methods.append(req["method"])
            self.assertNotIn("bridge_key", body.decode("utf-8"))
            if req["method"] == "createTask":
                return 200, json.dumps({
                    "ok": True,
                    "result": {"task": {"task_id": "a" * 32, "state": "queued"}, "deduplicated": False},
                }).encode("utf-8")
            return 200, json.dumps({"ok": True, "result": {"task_id": "a" * 32, "state": "ok"}}).encode("utf-8")

        port = HttpBridgeBrokerPort("https://bridge.local/bridge", bridge_key="secret_k", transport=_rpc_transport)
        created = port.create_task(self.peer_principal, {"instructions": "gw_call:gne_fs_stat"})
        self.assertEqual(created["task_id"], "a" * 32)
        self.assertEqual(seen_headers[0]["Authorization"], "Bearer secret_k")

        port.get_task("a" * 32)
        port.claim_task(self.peer_principal, "a" * 32)
        port.start_running(self.peer_principal, "a" * 32, "l" * 32)
        port.heartbeat(self.peer_principal, "a" * 32, "l" * 32)
        port.submit_result(self.peer_principal, "a" * 32, {
            "lease_id": "l" * 32,
            "result_idempotency_key": "res-1",
            "summary": "done",
            "result": {"ok": True},
            "artifacts": [],
        })
        port.fail_task(self.peer_principal, "a" * 32, {"code": "E"}, lease_id="l" * 32)
        port.cancel_task(self.peer_principal, "a" * 32)
        port.reconcile_dispatch(self.peer_principal, "a" * 32, target_state="waiting_for_agent")

        self.assertEqual(
            seen_methods,
            ["createTask", "getTask", "claimTask", "startRunning", "heartbeat", "submitResult", "failTask", "cancelTask", "reconcileDispatch"],
        )

        # Flat D1 lease columns normalized
        flat = normalize_broker_task_dto({
            "task_id": "a" * 32,
            "context_json": json.dumps({"payload": {"op": "stat"}}),
            "lease_token": "l" * 32,
            "lease_owner_agent": "gemini",
            "lease_owner_principal": "u_gemini",
            "lease_acquired_at": "2026-12-16T00:00:00Z",
            "heartbeat_at": "2026-12-16T00:00:10Z",
            "lease_expires_at": "2026-12-16T00:01:00Z",
        })
        self.assertEqual(flat["payload"], {"op": "stat"})
        self.assertEqual(flat["lease"]["lease_token"], "l" * 32)
        self.assertEqual(flat["lease"]["lease_id"], "l" * 32)
        self.assertEqual(flat["lease"]["owner_principal_id"], "u_gemini")
        self.assertEqual(flat["lease"]["heartbeat_at"], "2026-12-16T00:00:10Z")


if __name__ == "__main__":
    unittest.main()
