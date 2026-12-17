from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(_GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_DIR))

from broker_gne_adapter import (  # noqa: E402
    ALLOWED_TRANSITIONS,
    BrokerAdapterError,
    GneBrokerAdapter,
    TrustedPrincipal,
    compute_artifact_sha256,
    compute_request_sha256,
    register_broker_gne_tools,
    to_js_runtime_task,
    to_schema_task,
)
from broker_gne_adapter.normalization import (  # noqa: E402
    normalize_artifact_ref_to_js,
    normalize_artifact_ref_to_schema,
    normalize_result_envelope_to_js,
    normalize_result_envelope_to_schema,
    validate_state_transition,
)
from gne.dispatch import get_request_context  # noqa: E402


class InMemoryBrokerStub:
    """Minimal in-memory BrokerPort stub for isolated adapter unit tests."""

    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}
        self.idempotency_index: dict[str, str] = {}
        self.heartbeats: list[tuple[str, str, int]] = []

    def create_task(self, principal: TrustedPrincipal, request: dict) -> dict:
        idem = request["idempotency_key"]
        if idem in self.idempotency_index:
            existing = self.tasks[self.idempotency_index[idem]]
            if existing["request_sha256"] != request["request_sha256"]:
                raise BrokerAdapterError("IDEMPOTENCY_CONFLICT", "Idempotency key reused with different payload.")
            return existing
        task_id = uuid.uuid4().hex
        task = {
            "task_id": task_id,
            "idempotency_key": idem,
            "request_sha256": request["request_sha256"],
            "correlation_id": request["correlation_id"],
            "root_task_id": request.get("root_task_id", task_id),
            "parent_task_id": request.get("parent_task_id"),
            "hop_count": request.get("hop_count", 0),
            "max_hops": request.get("max_hops", 4),
            "source_agent": request["source_agent"],
            "target_agent": request["target_agent"],
            "state": "queued",
            "lease": None,
            "result_envelope": None,
            "artifacts": [],
        }
        self.tasks[task_id] = task
        self.idempotency_index[idem] = task_id
        return task

    def get_task(self, task_id: str) -> dict:
        return self.tasks[task_id]

    def claim_task(self, principal: TrustedPrincipal, task_id: str, *, lease_ttl_ms: int = 30_000) -> dict:
        task = self.tasks[task_id]
        task["state"] = "claimed"
        task["lease"] = {"lease_id": f"lease_{task_id[:8]}", "owner_agent": principal.agent_id}
        return task

    def start_running(self, principal: TrustedPrincipal, task_id: str, lease_id: str) -> dict:
        task = self.tasks[task_id]
        task["state"] = "running"
        return task

    def heartbeat(self, principal: TrustedPrincipal, task_id: str, lease_id: str, *, extend_ms: int = 30_000) -> dict:
        self.heartbeats.append((task_id, lease_id, extend_ms))
        return self.tasks[task_id]

    def submit_result(self, principal: TrustedPrincipal, task_id: str, result_request: dict) -> dict:
        task = self.tasks[task_id]
        task["state"] = "completed"
        task["result_envelope"] = result_request["result"]
        task["artifacts"] = list(result_request.get("artifacts", []))
        return task

    def fail_task(self, principal: TrustedPrincipal, task_id: str, error_envelope: dict, lease_id: str | None = None) -> dict:
        task = self.tasks[task_id]
        task["state"] = "failed"
        return task

    def cancel_task(self, principal: TrustedPrincipal, task_id: str, reason: str = "Cancelled by caller.") -> dict:
        task = self.tasks[task_id]
        task["state"] = "cancelled"
        task["lease"] = None
        return task

    def reconcile_dispatch(
        self,
        principal: TrustedPrincipal,
        task_id: str,
        *,
        target_state: str,
        notes: str = "",
        error_envelope: dict | None = None,
    ) -> dict:
        task = self.tasks[task_id]
        if target_state not in ALLOWED_TRANSITIONS[task["state"]]:
            raise BrokerAdapterError("INVALID_TRANSITION", f"Cannot transition {task['state']} -> {target_state}")
        task["state"] = target_state
        return task


class _FakeFastMCP:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, **kwargs):
        name = kwargs["name"]

        def _decorator(fn):
            self.tools[name] = fn
            return fn

        return _decorator


class _PermissivePolicyStub:
    def authorize(self, principal, *, root_id, operation, args):
        return dict(args)


class BrokerGneAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.broker = InMemoryBrokerStub()
        from broker_gne_adapter.capability_registry import CapabilityRegistry, parse_principal_bindings
        _reg = CapabilityRegistry(
            principal_bindings=parse_principal_bindings({
                "prin_" + ("a" * 32): {"profile_id": "chatgpt1", "allowed_roots": {"root_ws": {"access": "rw", "terminal": False}}},
                "prin_" + ("b" * 32): {"profile_id": "gemini", "allowed_roots": {"root_ws": {"access": "rw", "terminal": False}}},
            })
        )
        self.adapter = GneBrokerAdapter(self.broker, policy_guard=_PermissivePolicyStub(), capability_registry=_reg)
        self.chatgpt = TrustedPrincipal(principal_id="prin_" + ("a" * 32), role="peer", agent_id="chatgpt")
        self.gemini = TrustedPrincipal(principal_id="prin_" + ("b" * 32), role="peer", agent_id="gemini")

    def test_symmetric_peer_task_and_idempotency(self) -> None:
        payload = {"b": 2, "a": 1}
        t1 = self.adapter.create_peer_task(
            self.chatgpt,
            target_agent="gemini",
            idempotency_key="idem-001",
            payload=payload,
            correlation_id="corr-1",
        )
        t2 = self.adapter.create_peer_task(
            self.chatgpt,
            target_agent="gemini",
            idempotency_key="idem-001",
            payload={"a": 1, "b": 2},
            correlation_id="corr-1",
        )
        self.assertEqual(t1["task_id"], t2["task_id"])
        self.assertEqual(t1["request_sha256"], compute_request_sha256(payload))

        # Reverse direction: Gemini -> ChatGPT
        t3 = self.adapter.create_peer_task(
            self.gemini,
            target_agent="chatgpt",
            idempotency_key="idem-002",
            payload={"msg": "back"},
            correlation_id="corr-1",
            parent_task=t1,
        )
        self.assertEqual(t3["root_task_id"], t1["task_id"])
        self.assertEqual(t3["parent_task_id"], t1["task_id"])
        self.assertEqual(t3["hop_count"], 1)

    def test_max_hops_enforced(self) -> None:
        parent = {"task_id": "a" * 32, "correlation_id": "corr-x", "root_task_id": "a" * 32, "hop_count": 2, "max_hops": 2}
        with self.assertRaises(BrokerAdapterError) as ctx:
            self.adapter.create_peer_task(
                self.chatgpt,
                target_agent="gemini",
                idempotency_key="idem-hop",
                payload={"x": 1},
                correlation_id="corr-x",
                parent_task=parent,
                max_hops=2,
            )
        self.assertEqual(ctx.exception.code, "MAX_HOPS_EXCEEDED")

    def test_execute_with_lease_heartbeat_context_and_artifact_sha256(self) -> None:
        task = self.adapter.create_peer_task(
            self.chatgpt,
            target_agent="gemini",
            idempotency_key="idem-exec-1",
            payload={"op": "stat"},
            correlation_id="corr-exec",
        )
        claimed = self.broker.claim_task(self.gemini, task["task_id"])
        lease_id = claimed["lease"]["lease_id"]

        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "hello.txt"
            sample.write_text("hello stage2", encoding="utf-8")
            art = compute_artifact_sha256("hello.txt", file_path=sample, content_type="text/plain")
            self.assertEqual(art.sha256, hashlib.sha256(b"hello stage2").hexdigest())

            done = self.adapter.execute_with_lease(
                self.gemini,
                task_id=task["task_id"],
                lease_id=lease_id,
                tool_name="gne_fs_stat",
                args={"path": str(sample)},
                artifacts=[art],
                trusted_root_id="root_ws",
            )
        self.assertEqual(done["state"], "completed")
        self.assertEqual(len(self.broker.heartbeats), 1)
        self.assertEqual(done["artifacts"][0]["sha256"], art.sha256)
        self.assertEqual(get_request_context(), {})

    def test_cancel_and_cleanup(self) -> None:
        task = self.adapter.create_peer_task(
            self.chatgpt,
            target_agent="gemini",
            idempotency_key="idem-cancel-1",
            payload={"op": "cancel"},
            correlation_id="corr-cancel",
        )
        res = self.adapter.cancel_and_cleanup(self.chatgpt, task_id=task["task_id"], reason="user_abort")
        self.assertEqual(res["task"]["state"], "cancelled")
        self.assertIn("cleanup", res)

    def test_dispatch_uncertain_reconciliation_blocks_replay(self) -> None:
        task = self.adapter.create_peer_task(
            self.chatgpt,
            target_agent="gemini",
            idempotency_key="idem-uncertain-1",
            payload={"op": "wake"},
            correlation_id="corr-uncertain",
        )
        task["state"] = "dispatch_uncertain"

        with self.assertRaises(BrokerAdapterError) as ctx:
            self.adapter.reconcile_uncertain_dispatch(
                self.chatgpt, task_id=task["task_id"], target_state="queued"
            )
        self.assertEqual(ctx.exception.code, "REPLAY_FORBIDDEN")

        reconciled = self.adapter.reconcile_uncertain_dispatch(
            self.chatgpt,
            task_id=task["task_id"],
            target_state="waiting_for_agent",
            notes="confirmed receipt",
        )
        self.assertEqual(reconciled["state"], "waiting_for_agent")

    def test_register_broker_gne_tools_idempotent(self) -> None:
        mcp = _FakeFastMCP()
        with self.assertRaises(BrokerAdapterError) as ctx:
            register_broker_gne_tools(mcp, self.adapter)
        self.assertEqual(ctx.exception.code, "RAW_FASTMCP_UNSUPPORTED")

    def test_schema_js_round_trip_preserves_principal_lease_heartbeat_max_hops(self) -> None:
        schema_task = {
            "task_id": "b" * 32,
            "source_agent": "chatgpt",
            "target_agent": "gemini",
            "authenticated_principal": {
                "principal_id": "user_chatgpt",
                "agent_id": "chatgpt",
                "role": "peer",
                "auth_method": "mcp_oauth",
            },
            "max_hops": 6,
            "lease": {
                "owner_agent": "gemini",
                "owner_principal_id": "user_gemini",
                "lease_token": "c" * 32,
                "acquired_at": "2026-12-15T00:00:00Z",
                "expires_at": "2026-12-15T00:00:30Z",
            },
            "heartbeat": {
                "last_heartbeat_at": "2026-12-15T00:00:10Z",
                "heartbeat_count": 2,
                "timeout_ms": 30000,
            },
        }
        js_task = to_js_runtime_task(schema_task)
        self.assertEqual(js_task["authenticated_principal"], "user_chatgpt")
        self.assertEqual(js_task["lease"]["lease_id"], "c" * 32)
        self.assertEqual(js_task["lease"]["owner_principal"], "user_gemini")
        self.assertEqual(js_task["lease"]["heartbeat_at"], "2026-12-15T00:00:10Z")
        self.assertNotIn("heartbeat", js_task)

        round_tripped = to_schema_task(
            js_task,
            principal=self.chatgpt,
            auth_method="mcp_oauth",
            heartbeat_count=2,
            timeout_ms=30000,
        )
        schema_task["authenticated_principal"]["principal_id"] = self.chatgpt.principal_id
        self.assertEqual(round_tripped, schema_task)

    def test_normalization_rejects_silent_guessing_and_max_hops_drift(self) -> None:
        with self.assertRaises(BrokerAdapterError) as ctx_hops:
            to_js_runtime_task({
                "authenticated_principal": {"principal_id": "u1"},
                "max_hops": 12,
                "heartbeat": {"last_heartbeat_at": None, "heartbeat_count": 0, "timeout_ms": 30000},
                "lease": None,
            })
        self.assertEqual(ctx_hops.exception.code, "MAX_HOPS_DRIFT")

        with self.assertRaises(BrokerAdapterError) as ctx_auth:
            to_schema_task(
                {"authenticated_principal": "u1", "source_agent": "chatgpt", "max_hops": 4, "lease": None},
                heartbeat_count=0,
                timeout_ms=30000,
            )
        self.assertEqual(ctx_auth.exception.code, "MISSING_AUTH_METHOD")

        with self.assertRaises(BrokerAdapterError) as ctx_hb:
            to_schema_task(
                {"authenticated_principal": "u1", "source_agent": "chatgpt", "max_hops": 4, "lease": None},
                auth_method="mcp_oauth",
            )
        self.assertEqual(ctx_hb.exception.code, "MISSING_HEARTBEAT_METADATA")

    def test_result_envelope_and_artifact_ref_round_trip(self) -> None:
        schema_res = {
            "result_idempotency_key": "res-idem-1",
            "submitted_at": "2026-12-15T00:01:00Z",
            "submitted_by_principal": {
                "principal_id": "user_gemini",
                "agent_id": "gemini",
                "role": "peer",
                "auth_method": "connector_token",
            },
            "summary": "Completed file stat",
            "payload": {"ok": True},
            "payload_sha256": "d" * 64,
            "artifacts": [
                {"path": "out/report.json", "sha256": "e" * 64, "size_bytes": 42, "media_type": "application/json"}
            ],
        }
        js_res = normalize_result_envelope_to_js(schema_res)
        self.assertEqual(js_res["idempotency_key"], "res-idem-1")
        self.assertEqual(js_res["result_sha256"], "d" * 64)
        self.assertEqual(js_res["submitted_by_principal"], "user_gemini")
        self.assertEqual(js_res["artifacts"][0]["name"], "out/report.json")
        self.assertEqual(js_res["artifacts"][0]["content_type"], "application/json")

        back = normalize_result_envelope_to_schema(
            js_res, principal=self.gemini, auth_method="connector_token"
        )
        schema_res["submitted_by_principal"]["principal_id"] = self.gemini.principal_id
        self.assertEqual(back, schema_res)

    def test_invalid_state_transitions_rejected(self) -> None:
        for src, dst in [
            ("completed", "running"),
            ("failed", "queued"),
            ("cancelled", "claimed"),
            ("dispatch_uncertain", "queued"),
            ("dispatch_uncertain", "dispatching"),
            ("queued", "completed"),
        ]:
            with self.assertRaises(BrokerAdapterError) as ctx:
                validate_state_transition(src, dst)
            self.assertEqual(ctx.exception.code, "INVALID_TRANSITION")

    def test_adversarial_lease_owner_and_state_checks(self) -> None:
        task = self.adapter.create_peer_task(
            self.chatgpt,
            target_agent="gemini",
            idempotency_key="idem-adv-lease",
            payload={"op": "stat"},
            correlation_id="corr-adv-1",
        )
        claimed = self.broker.claim_task(self.gemini, task["task_id"])
        lease_id = claimed["lease"]["lease_id"]

        with self.assertRaises(BrokerAdapterError) as ctx_owner:
            self.adapter.execute_with_lease(
                self.chatgpt,
                task_id=task["task_id"],
                lease_id=lease_id,
                tool_name="gne_host_capabilities",
                args={},
                trusted_root_id="root_ws",
            )
        self.assertEqual(ctx_owner.exception.code, "LEASE_OWNER_MISMATCH")

        task["state"] = "stalled"
        with self.assertRaises(BrokerAdapterError) as ctx_state:
            self.adapter.execute_with_lease(
                self.gemini,
                task_id=task["task_id"],
                lease_id=lease_id,
                tool_name="gne_host_capabilities",
                args={},
                trusted_root_id="root_ws",
            )
        self.assertEqual(ctx_state.exception.code, "INVALID_TASK_STATE")

    def test_adversarial_role_and_negative_hop_rejected(self) -> None:
        bad_role = TrustedPrincipal(principal_id="u_bad", role="admin", agent_id="chatgpt")
        with self.assertRaises(BrokerAdapterError) as ctx_role:
            self.adapter.create_peer_task(
                bad_role,
                target_agent="gemini",
                idempotency_key="idem-adv-role",
                payload={"x": 1},
                correlation_id="corr-adv-2",
            )
        self.assertEqual(ctx_role.exception.code, "FORBIDDEN_ROLE")

        with self.assertRaises(BrokerAdapterError) as ctx_hop:
            self.adapter.create_peer_task(
                self.chatgpt,
                target_agent="gemini",
                idempotency_key="idem-adv-hop",
                payload={"x": 1},
                correlation_id="corr-adv-3",
                parent_task={"task_id": "a" * 32, "correlation_id": "corr-adv-3", "hop_count": -1},
            )
        self.assertEqual(ctx_hop.exception.code, "INVALID_HOP_COUNT")

    def test_adversarial_artifact_path_traversal_and_oversize(self) -> None:
        for bad_path in ("../secret.txt", "/etc/passwd", "C:\\Windows\\win.ini"):
            with self.assertRaises(BrokerAdapterError) as ctx_path:
                compute_artifact_sha256(bad_path, data="x")
            self.assertEqual(ctx_path.exception.code, "INVALID_ARTIFACT_PATH")

        with self.assertRaises(BrokerAdapterError) as ctx_size:
            compute_artifact_sha256("ok.bin", data=b"0123456789", max_bytes=4)
        self.assertEqual(ctx_size.exception.code, "ARTIFACT_TOO_LARGE")

    def test_adversarial_partial_cleanup_receipt_on_gne_failure(self) -> None:
        task = self.adapter.create_peer_task(
            self.chatgpt,
            target_agent="gemini",
            idempotency_key="idem-adv-cleanup",
            payload={"op": "cancel"},
            correlation_id="corr-adv-4",
        )
        orig_cleanup = self.adapter.gne.cleanup_task
        self.adapter.gne.cleanup_task = lambda _tid: (_ for _ in ()).throw(RuntimeError("cleanup_boom"))
        try:
            res = self.adapter.cancel_and_cleanup(self.chatgpt, task_id=task["task_id"], reason="abort")
        finally:
            self.adapter.gne.cleanup_task = orig_cleanup
        self.assertEqual(res["task"]["state"], "cancelled")
        self.assertFalse(res["cleanup_receipt"]["ok"])
        self.assertIn("cleanup_boom", res["cleanup_receipt"]["error"])


if __name__ == "__main__":
    unittest.main()
