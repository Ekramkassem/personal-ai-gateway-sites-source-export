from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import tempfile
import unittest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(_GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_DIR))

from broker_gne_adapter.contract import ArtifactRef, BrokerAdapterError, TrustedPrincipal  # noqa: E402
from broker_gne_adapter.gw_call_adapter import (  # noqa: E402
    MAX_INLINE_RESULT_BYTES,
    DefaultGnePolicyGuard,
    GwCallGneAdapter,
)
from broker_gne_adapter.normalization import validate_state_transition  # noqa: E402
from broker_gne_adapter.test_broker_gne_adapter import InMemoryBrokerStub  # noqa: E402
import gne.dispatch as gne_dispatch  # noqa: E402


class GwCallAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.broker = InMemoryBrokerStub()
        self.policy = DefaultGnePolicyGuard({
            "root_ws": {"path": ".", "access": "rw", "terminal": False, "only": []},
            "root_ro": {"path": ".", "access": "r", "terminal": False, "only": ["ok.txt"]},
        })
        self._peer_bindings = {
            "prin_" + ("a" * 32): {
                "profile_id": "chatgpt1",
                "allowed_roots": {
                    "root_ws": {"access": "rw", "terminal": False},
                    "root_ro": {"access": "r", "terminal": False},
                },
            },
            "prin_" + ("b" * 32): {
                "profile_id": "gemini",
                "allowed_roots": {
                    "root_ws": {"access": "rw", "terminal": False},
                    "root_ro": {"access": "r", "terminal": False},
                },
            },
        }
        self.adapter = GwCallGneAdapter(self.broker, policy_guard=self.policy, principal_bindings=self._peer_bindings)
        self.peer_chatgpt = TrustedPrincipal(principal_id="prin_" + ("a" * 32), role="peer", agent_id="chatgpt")
        self.peer_gemini = TrustedPrincipal(principal_id="prin_" + ("b" * 32), role="peer", agent_id="gemini")
        self.owner_gemini = TrustedPrincipal(principal_id="u_owner", role="owner", agent_id="gemini")

    def test_gw_call_queued_receipt_and_lineage(self) -> None:
        receipt = self.adapter.handle_gw_call(
            self.peer_chatgpt,
            {
                "operation": "gne_fs_stat",
                "arguments": {"path": "ok.txt"},
                "idempotency_key": "gw-idem-1",
                "correlation_id": "corr-gw-1",
                "target_agent": "gemini",
            },
            trusted_root_id="root_ws",
        )
        self.assertEqual(receipt["status"], "queued")
        self.assertEqual(receipt["correlation_id"], "corr-gw-1")
        self.assertEqual(receipt["hop_count"], 0)

    def test_identity_spoof_rejected_in_envelope_and_arguments(self) -> None:
        with self.assertRaises(BrokerAdapterError) as ctx_env:
            self.adapter.handle_gw_call(
                self.peer_chatgpt,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": "."},
                    "idempotency_key": "gw-idem-spoof-1",
                    "correlation_id": "corr-spoof",
                    "actor": "forged_admin",
                },
            )
        self.assertEqual(ctx_env.exception.code, "FORGED_IDENTITY_OVERRIDE")

        with self.assertRaises(BrokerAdapterError) as ctx_arg:
            self.adapter.handle_gw_call(
                self.peer_chatgpt,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": ".", "task_id": "forged"},
                    "idempotency_key": "gw-idem-spoof-2",
                    "correlation_id": "corr-spoof",
                },
            )
        self.assertEqual(ctx_arg.exception.code, "FORGED_IDENTITY_OVERRIDE")

    def test_operation_allowlist_and_peer_vs_owner_distinction(self) -> None:
        with self.assertRaises(BrokerAdapterError) as ctx_unknown:
            self.adapter.handle_gw_call(
                self.owner_gemini,
                {
                    "operation": "nonexistent_tool",
                    "arguments": {},
                    "idempotency_key": "gw-idem-unk",
                    "correlation_id": "corr-unk",
                },
            )
        self.assertEqual(ctx_unknown.exception.code, "UNSUPPORTED_OPERATION")

        with self.assertRaises(BrokerAdapterError) as ctx_peer:
            self.adapter.handle_gw_call(
                self.peer_chatgpt,
                {
                    "operation": "gne_fs_write",
                    "arguments": {"path": "x.txt", "content": "hi"},
                    "idempotency_key": "gw-idem-priv",
                    "correlation_id": "corr-priv",
                },
            )
        self.assertEqual(ctx_peer.exception.code, "CAPABILITY_FORBIDDEN")

    def test_execute_now_with_lease_and_error_mapping(self) -> None:
        queued = self.adapter.handle_gw_call(
            self.peer_chatgpt,
            {
                "operation": "gne_host_capabilities",
                "arguments": {},
                "idempotency_key": "gw-idem-exec",
                "correlation_id": "corr-exec",
                "target_agent": "gemini",
            },
            trusted_root_id="root_ws",
        )
        claimed = self.broker.claim_task(self.peer_gemini, queued["task_id"])
        lease_id = claimed["lease"]["lease_id"]

        done = self.adapter.handle_gw_call(
            self.peer_gemini,
            {
                "operation": "gne_host_capabilities",
                "arguments": {},
                "idempotency_key": "gw-idem-exec",
                "correlation_id": "corr-exec",
                "target_agent": "chatgpt",
            },
            execute_now=True,
            task_id=queued["task_id"],
            lease_id=lease_id,
            trusted_root_id="root_ws",
        )
        self.assertEqual(done["status"], "completed")
        self.assertIsNotNone(done["result_envelope"])

        # Pre-execution error on completed task raises INVALID_TASK_STATE and never mutates completed task
        with self.assertRaises(BrokerAdapterError) as ctx_done:
            self.adapter.handle_gw_call(
                self.peer_gemini,
                {
                    "operation": "gne_host_capabilities",
                    "arguments": {},
                    "idempotency_key": "gw-idem-exec",
                    "correlation_id": "corr-exec",
                    "target_agent": "chatgpt",
                },
                execute_now=True,
                task_id=queued["task_id"],
                lease_id="wrong_lease",
                trusted_root_id="root_ws",
            )
        self.assertEqual(ctx_done.exception.code, "INVALID_TASK_STATE")
        self.assertEqual(self.broker.get_task(queued["task_id"])["state"], "completed")

    def test_cancel_cleanup_and_dispatch_uncertain_no_replay(self) -> None:
        queued = self.adapter.handle_gw_call(
            self.peer_chatgpt,
            {
                "operation": "gne_fs_stat",
                "arguments": {"path": "ok.txt"},
                "idempotency_key": "gw-idem-cancel",
                "correlation_id": "corr-cancel",
                "target_agent": "gemini",
            },
            trusted_root_id="root_ws",
        )
        res = self.adapter.core.cancel_and_cleanup(self.peer_chatgpt, task_id=queued["task_id"])
        self.assertEqual(res["task"]["state"], "cancelled")
        self.assertTrue(res["cleanup_receipt"]["ok"])

        self.broker.tasks[queued["task_id"]]["state"] = "dispatch_uncertain"
        with self.assertRaises(BrokerAdapterError) as ctx_replay:
            self.adapter.core.reconcile_uncertain_dispatch(
                self.peer_chatgpt, task_id=queued["task_id"], target_state="queued"
            )
        self.assertEqual(ctx_replay.exception.code, "REPLAY_FORBIDDEN")

    def test_real_gne_dispatch_context_propagation_and_stripping(self) -> None:
        captured_ctx: dict[str, str | None] = {}

        def _fake_handler(path: str) -> dict[str, object]:
            captured_ctx.update(gne_dispatch.get_request_context())
            return {"ok": True, "path": path, "observed_ctx": dict(captured_ctx)}

        import gne.fs as gne_fs

        orig_fn = gne_fs.get_file_info
        gne_fs.get_file_info = _fake_handler
        try:
            queued = self.adapter.handle_gw_call(
                self.peer_chatgpt,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": "sample.txt"},
                    "idempotency_key": "gw-real-dispatch-1",
                    "correlation_id": "corr-real-1",
                    "target_agent": "gemini",
                },
                trusted_root_id="root_ws",
            )
            claimed = self.broker.claim_task(self.peer_gemini, queued["task_id"])
            done = self.adapter.handle_gw_call(
                self.peer_gemini,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": "sample.txt"},
                    "idempotency_key": "gw-real-dispatch-1",
                    "correlation_id": "corr-real-1",
                    "target_agent": "chatgpt",
                },
                execute_now=True,
                task_id=queued["task_id"],
                lease_id=claimed["lease"]["lease_id"],
                trusted_root_id="root_ws",
            )
        finally:
            gne_fs.get_file_info = orig_fn

        self.assertEqual(done["status"], "completed")
        self.assertEqual(captured_ctx["actor"], self.peer_gemini.principal_id)
        self.assertEqual(captured_ctx["owner_agent"], "gemini")
        self.assertEqual(captured_ctx["run_id"], "corr-real-1")
        self.assertEqual(captured_ctx["task_id"], queued["task_id"])
        # Context must be stripped after dispatch returns
        self.assertEqual(gne_dispatch.get_request_context(), {})

    def test_job_state_transitions_and_task_scoped_cleanup(self) -> None:
        for src, dst in [
            ("queued", "claimed"),
            ("claimed", "running"),
            ("running", "completed"),
            ("running", "failed"),
            ("running", "cancelled"),
            ("dispatching", "dispatch_uncertain"),
            ("dispatch_uncertain", "cancelled"),
        ]:
            validate_state_transition(src, dst)

        for src, dst in [
            ("dispatch_uncertain", "queued"),
            ("dispatch_uncertain", "dispatching"),
            ("completed", "running"),
        ]:
            with self.assertRaises(BrokerAdapterError) as ctx:
                validate_state_transition(src, dst)
            self.assertEqual(ctx.exception.code, "INVALID_TRANSITION")

        cleaned_ids: list[str] = []
        orig_cleanup = self.adapter.core.gne.cleanup_task
        self.adapter.core.gne.cleanup_task = lambda tid: (cleaned_ids.append(tid) or {"task_id": tid})
        try:
            q1 = self.adapter.handle_gw_call(
                self.peer_chatgpt,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": "ok.txt"},
                    "idempotency_key": "gw-scope-1",
                    "correlation_id": "corr-scope-1",
                    "target_agent": "gemini",
                },
                trusted_root_id="root_ws",
            )
            self.adapter.core.cancel_and_cleanup(self.peer_chatgpt, task_id=q1["task_id"])
        finally:
            self.adapter.core.gne.cleanup_task = orig_cleanup
        self.assertEqual(cleaned_ids, [q1["task_id"]])

    def test_policy_fail_closed_and_no_invoke_on_denial(self) -> None:
        invoked: list[str] = []
        orig_invoke = self.adapter.core.gne.invoke_tool
        self.adapter.core.gne.invoke_tool = lambda t, a, c: (invoked.append(t) or {})
        try:
            q = self.adapter.handle_gw_call(
                self.peer_chatgpt,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": "ok.txt"},
                    "idempotency_key": "gw-pol-1",
                    "correlation_id": "corr-pol-1",
                    "target_agent": "gemini",
                },
                trusted_root_id="root_ws",
            )
            claimed = self.broker.claim_task(self.peer_gemini, q["task_id"])
            with self.assertRaises(BrokerAdapterError) as ctx_den:
                self.adapter.handle_gw_call(
                    self.peer_gemini,
                    {
                        "operation": "gne_fs_stat",
                        "arguments": {"path": "ok.txt"},
                        "idempotency_key": "gw-pol-1",
                        "correlation_id": "corr-pol-1",
                        "target_agent": "chatgpt",
                    },
                    execute_now=True,
                    task_id=q["task_id"],
                    lease_id=claimed["lease"]["lease_id"],
                    trusted_root_id="untrusted_root",
                )
            self.assertIn(ctx_den.exception.code, ("CAPABILITY_FORBIDDEN", "ROOT_GRANT_DENIED"))
            self.assertEqual(invoked, [])

            # Missing guard fails closed
            no_guard = GwCallGneAdapter(self.broker, policy_guard=None)
            no_guard.capability_registry.principal_bindings.update(self.adapter.capability_registry.principal_bindings)
            with self.assertRaises(BrokerAdapterError) as ctx_ng:
                no_guard.handle_gw_call(
                    self.peer_gemini,
                    {
                        "operation": "gne_fs_stat",
                        "arguments": {"path": "ok.txt"},
                        "idempotency_key": "gw-pol-1",
                        "correlation_id": "corr-pol-1",
                    },
                    execute_now=True,
                    lease_id=claimed["lease"]["lease_id"],
                    trusted_root_id="root_ws",
                )
            self.assertEqual(ctx_ng.exception.code, "POLICY_GUARD_MISSING")
        finally:
            self.adapter.core.gne.invoke_tool = orig_invoke

    def test_sensitive_path_and_protected_write_denial(self) -> None:
        for bad in ("secret.dpapi", "KEY.DPAPI", "credentials.json", "Credentials/a.txt", ".env", "CON.txt"):
            with self.assertRaises(BrokerAdapterError) as ctx:
                self.policy.authorize(self.owner_gemini, root_id="root_ws", operation="gne_fs_read", args={"path": bad})
            self.assertEqual(ctx.exception.code, "SENSITIVE_PATH_DENIED")

        for bad_rel in ("C:/Windows/win.ini", "\\\\server\\share\\x", "\\\\.\\PhysicalDrive0", "a/../b"):
            with self.assertRaises(BrokerAdapterError) as ctx_rel:
                self.policy.authorize(self.owner_gemini, root_id="root_ws", operation="gne_fs_read", args={"path": bad_rel})
            self.assertEqual(ctx_rel.exception.code, "INVALID_PATH")

        for prot in ("Gateway/gateway_v8.py", "OwnerPolicy/rules.json", "Logs/audit.log"):
            with self.assertRaises(BrokerAdapterError) as ctx_w:
                self.policy.authorize(
                    self.owner_gemini,
                    root_id="root_ws",
                    operation="gne_fs_write",
                    args={"path": prot},
                )
            self.assertEqual(ctx_w.exception.code, "PROTECTED_WRITE_DENIED")

    def test_oversized_result_spill_boundary_and_hash_mismatch(self) -> None:
        class _FakeSpill:
            def __init__(self, tamper: bool = False) -> None:
                self.tamper = tamper

            def spill(self, task_id: str, payload_bytes: bytes, *, content_type: str = "application/json") -> ArtifactRef:
                digest = "0" * 64 if self.tamper else hashlib.sha256(payload_bytes).hexdigest()
                return ArtifactRef(name=f"spill/{task_id}.json", sha256=digest, size_bytes=len(payload_bytes), content_type=content_type)

        big_adapter = GwCallGneAdapter(self.broker, policy_guard=self.policy, spill_port=_FakeSpill())
        big_adapter.capability_registry.principal_bindings.update(self.adapter.capability_registry.principal_bindings)
        big_adapter.core.gne.invoke_tool = lambda t, a, c: {"blob": "x" * (MAX_INLINE_RESULT_BYTES + 100)}
        q = big_adapter.handle_gw_call(
            self.peer_chatgpt,
            {
                "operation": "gne_host_capabilities",
                "arguments": {},
                "idempotency_key": "gw-spill-1",
                "correlation_id": "corr-spill-1",
                "target_agent": "gemini",
            },
            trusted_root_id="root_ws",
        )
        claimed = self.broker.claim_task(self.peer_gemini, q["task_id"])
        done = big_adapter.handle_gw_call(
            self.peer_gemini,
            {
                "operation": "gne_host_capabilities",
                "arguments": {},
                "idempotency_key": "gw-spill-1",
                "correlation_id": "corr-spill-1",
                "target_agent": "chatgpt",
            },
            execute_now=True,
            task_id=q["task_id"],
            lease_id=claimed["lease"]["lease_id"],
            trusted_root_id="root_ws",
        )
        self.assertEqual(done["status"], "completed")
        self.assertIsNone(done["result_envelope"])
        self.assertEqual(len(done["artifacts"]), 1)

        # Hash mismatch must fail closed
        tamper_adapter = GwCallGneAdapter(self.broker, policy_guard=self.policy, spill_port=_FakeSpill(tamper=True))
        tamper_adapter.capability_registry.principal_bindings.update(self.adapter.capability_registry.principal_bindings)
        tamper_adapter.core.gne.invoke_tool = lambda t, a, c: {"blob": "x" * (MAX_INLINE_RESULT_BYTES + 100)}
        q2 = tamper_adapter.handle_gw_call(
            self.peer_chatgpt,
            {
                "operation": "gne_host_capabilities",
                "arguments": {},
                "idempotency_key": "gw-spill-2",
                "correlation_id": "corr-spill-2",
                "target_agent": "gemini",
            },
            trusted_root_id="root_ws",
        )
        c2 = self.broker.claim_task(self.peer_gemini, q2["task_id"])
        err = tamper_adapter.handle_gw_call(
            self.peer_gemini,
            {
                "operation": "gne_host_capabilities",
                "arguments": {},
                "idempotency_key": "gw-spill-2",
                "correlation_id": "corr-spill-2",
                "target_agent": "chatgpt",
            },
            execute_now=True,
            task_id=q2["task_id"],
            lease_id=c2["lease"]["lease_id"],
            trusted_root_id="root_ws",
        )
        self.assertEqual(err["status"], "failed")
        self.assertEqual(err["error_envelope"]["code"], "SPILL_HASH_MISMATCH")

    def test_forged_run_id_rejected_and_direct_execute_with_lease_guarded(self) -> None:
        # 1. gw_call rejects forged run_id in arguments
        with self.assertRaises(BrokerAdapterError) as ctx_run:
            self.adapter.handle_gw_call(
                self.peer_chatgpt,
                {
                    "operation": "gne_fs_stat",
                    "arguments": {"path": "ok.txt", "run_id": "forged_run"},
                    "idempotency_key": "gw-forged-run-1",
                    "correlation_id": "corr-forged-run",
                },
                trusted_root_id="root_ws",
            )
        self.assertEqual(ctx_run.exception.code, "FORGED_IDENTITY_OVERRIDE")

        # 2. Direct GneBrokerAdapter.execute_with_lease enforces policy_guard
        q = self.adapter.handle_gw_call(
            self.peer_chatgpt,
            {
                "operation": "gne_fs_stat",
                "arguments": {"path": "ok.txt"},
                "idempotency_key": "gw-direct-guard-1",
                "correlation_id": "corr-direct-1",
                "target_agent": "gemini",
            },
            trusted_root_id="root_ws",
        )
        claimed = self.broker.claim_task(self.peer_gemini, q["task_id"])
        with self.assertRaises(BrokerAdapterError) as ctx_direct:
            self.adapter.core.execute_with_lease(
                self.peer_gemini,
                task_id=q["task_id"],
                lease_id=claimed["lease"]["lease_id"],
                tool_name="gne_fs_stat",
                args={"path": "secret.dpapi"},
                trusted_root_id="root_ws",
            )
        self.assertIn(ctx_direct.exception.code, ("CAPABILITY_FORBIDDEN", "SENSITIVE_PATH_DENIED"))

    def test_broker_system_and_cross_task_session_tools_blocked_for_peer(self) -> None:
        sys_principal = TrustedPrincipal(principal_id="sys_1", role="broker_system", agent_id="chatgpt")
        with self.assertRaises(BrokerAdapterError) as ctx_sys:
            self.adapter.handle_gw_call(
                sys_principal,
                {
                    "operation": "gne_host_capabilities",
                    "arguments": {},
                    "idempotency_key": "gw-sys-1",
                    "correlation_id": "corr-sys-1",
                },
                trusted_root_id="root_ws",
            )
        self.assertEqual(ctx_sys.exception.code, "CAPABILITY_FORBIDDEN")

        for session_tool in ("gne_term_read", "gne_term_list", "gne_search_read", "gne_search_stop"):
            with self.assertRaises(BrokerAdapterError) as ctx_peer:
                self.adapter.handle_gw_call(
                    self.peer_chatgpt,
                    {
                        "operation": session_tool,
                        "arguments": {},
                        "idempotency_key": f"gw-sess-{session_tool}",
                        "correlation_id": "corr-sess-1",
                    },
                    trusted_root_id="root_ws",
                )
            self.assertEqual(ctx_peer.exception.code, "CAPABILITY_FORBIDDEN")



    def _seed_worker_task(self, *, payload=None, target_agent="chatgpt", lease_id="worker-lease-token", owner_principal_id="prin_" + ("a" * 32)):
        from datetime import datetime, timedelta, timezone
        task_id = "a" * 32
        self.broker.tasks[task_id] = {
            "task_id": task_id,
            "request_sha256": "b" * 64,  # Worker hashes the complete task request, not payload alone.
            "correlation_id": "corr-worker-task",
            "root_task_id": task_id,
            "parent_task_id": None,
            "hop_count": 0,
            "max_hops": 4,
            "source_agent": "gemini",
            "target_agent": target_agent,
            "instructions": "Run one guarded local operation.",
            "payload": payload if payload is not None else {
                "operation": "gne_fs_stat",
                "arguments": {"path": "ok.txt"},
            },
            "state": "claimed",
            "lease": {
                "lease_id": lease_id,
                "owner_agent": "chatgpt",
                "owner_principal_id": owner_principal_id,
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat(),
            },
            "artifacts": [],
        }
        return task_id

    def test_execute_worker_broker_task_uses_separate_broker_and_local_execution_principals(self) -> None:
        task_id = self._seed_worker_task()
        local_owner = TrustedPrincipal(principal_id="windows_owner", role="owner", agent_id="chatgpt")
        observed = {}
        checkpoint = []
        self.adapter.core.gne.invoke_tool = lambda name, args, ctx: (
            observed.update({"name": name, "args": dict(args), "ctx": dict(ctx)})
            or {"ok": True, "value": "executed-on-windows"}
        )

        done = self.adapter.execute_broker_task(
            self.peer_chatgpt,
            task_id=task_id,
            lease_id="worker-lease-token",
            trusted_root_id="root_ws",
            execution_principal=local_owner,
            result_checkpoint=checkpoint.append,
        )

        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["task_id"], task_id)
        self.assertEqual(len(checkpoint), 1)
        self.assertEqual(checkpoint[0]["lease_id"], "worker-lease-token")
        self.assertEqual(checkpoint[0]["result"]["value"], "executed-on-windows")
        self.assertEqual(self.broker.tasks[task_id]["state"], "completed")
        self.assertEqual(observed["name"], "gne_fs_stat")
        self.assertEqual(observed["ctx"]["actor"], "windows_owner")
        self.assertEqual(observed["ctx"]["owner_agent"], "chatgpt")
        self.assertEqual(observed["ctx"]["task_id"], task_id)
        self.assertEqual(self.broker.heartbeats[-1][0], task_id)

    def test_execute_worker_broker_task_rejects_untrusted_payload_target_lease_and_root(self) -> None:
        local_owner = TrustedPrincipal(principal_id="windows_owner", role="owner", agent_id="chatgpt")
        invoked = []
        self.adapter.core.gne.invoke_tool = lambda *args: (invoked.append(args) or {"ok": True})

        cases = [
            ({"operation": "gne_fs_stat", "arguments": {"path": "ok.txt"}, "actor": "forged"}, "FORGED_IDENTITY_OVERRIDE", "chatgpt", "worker-lease-token", "root_ws"),
            ({"operation": "unknown_operation", "arguments": {}}, "UNSUPPORTED_OPERATION", "chatgpt", "worker-lease-token", "root_ws"),
            ({"operation": "gne_fs_stat", "arguments": {"path": "ok.txt"}, "extra": True}, "INVALID_TASK_PAYLOAD", "chatgpt", "worker-lease-token", "root_ws"),
            ({"operation": "gne_fs_stat", "arguments": {"path": "ok.txt", "task_id": "forged"}}, "FORGED_IDENTITY_OVERRIDE", "chatgpt", "worker-lease-token", "root_ws"),
            ({"operation": "gne_fs_stat", "arguments": {"path": "ok.txt"}}, "TASK_TARGET_MISMATCH", "gemini", "worker-lease-token", "root_ws"),
            ({"operation": "gne_fs_stat", "arguments": {"path": "ok.txt"}}, "LEASE_MISMATCH", "chatgpt", "wrong-lease", "root_ws"),
            ({"operation": "gne_fs_stat", "arguments": {"path": "ok.txt"}}, "ROOT_GRANT_DENIED", "chatgpt", "worker-lease-token", "missing_root"),
        ]
        for i, (payload, code, target, lease, root) in enumerate(cases):
            with self.subTest(code=code, index=i):
                task_id = self._seed_worker_task(payload=payload, target_agent=target)
                with self.assertRaises(BrokerAdapterError) as ctx:
                    self.adapter.execute_broker_task(
                        self.peer_chatgpt,
                        task_id=task_id,
                        lease_id=lease,
                        trusted_root_id=root,
                        execution_principal=local_owner,
                        result_checkpoint=lambda value: None,
                    )
                if code == "ROOT_GRANT_DENIED":
                    self.assertIn(ctx.exception.code, ("CAPABILITY_FORBIDDEN", "ROOT_GRANT_DENIED"))
                else:
                    self.assertEqual(ctx.exception.code, code)
        self.assertEqual(invoked, [])

    def test_execute_worker_broker_task_requires_local_owner_principal_for_mutations(self) -> None:
        task_id = self._seed_worker_task(payload={
            "operation": "gne_fs_write",
            "arguments": {"path": "created.txt", "content": "safe"},
        })
        with self.assertRaises(BrokerAdapterError) as ctx:
            self.adapter.execute_broker_task(
                self.peer_chatgpt,
                task_id=task_id,
                lease_id="worker-lease-token",
                trusted_root_id="root_ws",
                execution_principal=self.peer_chatgpt,
                result_checkpoint=lambda value: None,
            )
        self.assertEqual(ctx.exception.code, "LOCAL_EXECUTION_PRINCIPAL_INVALID")

    def test_execute_worker_broker_task_can_checkpoint_without_submitting(self) -> None:
        task_id = self._seed_worker_task()
        local_owner = TrustedPrincipal(principal_id="windows_owner", role="owner", agent_id="chatgpt")
        checkpoint = []
        self.adapter.core.gne.invoke_tool = lambda name, args, ctx: {"ok": True, "value": "cached-only"}

        result = self.adapter.execute_broker_task(
            self.peer_chatgpt,
            task_id=task_id,
            lease_id="worker-lease-token",
            trusted_root_id="root_ws",
            execution_principal=local_owner,
            result_checkpoint=checkpoint.append,
            extend_ms=300_000,
            submit=False,
        )

        self.assertEqual(result["status"], "result_ready")
        self.assertEqual(result["result_request"], checkpoint[0])
        self.assertEqual(checkpoint[0]["result"]["value"], "cached-only")
        self.assertEqual(self.broker.tasks[task_id]["state"], "running")

if __name__ == "__main__":
    unittest.main()


