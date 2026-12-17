from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from broker_gne_adapter.contract import BrokerAdapterError
from broker_gne_adapter.worker_bridge import (
    BrokerTaskRunner,
    PENDING_SCHEMA,
    RemoteBrokerPort,
    derive_bridge_principal_id,
)


KEY = "a" * 64
TASK_ID = "1" * 32


class MemoryPendingStore:
    def __init__(self, value=None):
        self.value = copy.deepcopy(value)

    def load(self):
        return copy.deepcopy(self.value)

    def save(self, value):
        self.value = copy.deepcopy(dict(value))

    def clear(self):
        self.value = None


class FakeGne:
    def __init__(self):
        self.calls = []

    def invoke_tool(self, name, args, context):
        self.calls.append((name, dict(args), dict(context)))
        return {"ok": True, "exists": True, "path": args.get("path"), "value": "ran-on-windows"}

    def cleanup_task(self, task_id):
        return {"ok": True, "task_id": task_id}

    def register_tools(self, *args, **kwargs):
        return []


class FakeWorker:
    def __init__(self, *, state="waiting_for_agent", lease_active=False, lease_owner=None):
        self.principal_id = derive_bridge_principal_id(KEY)
        self.calls = []
        self.task = {
            "task_id": TASK_ID,
            "request_sha256": "b" * 64,
            "correlation_id": "corr-worker-bridge",
            "root_task_id": TASK_ID,
            "parent_task_id": None,
            "hop_count": 0,
            "max_hops": 4,
            "source_agent": "gemini",
            "target_agent": "chatgpt",
            "authenticated_principal_id": self.principal_id,
            "instructions": "Run one guarded GNE stat operation.",
            "payload": {"operation": "gne_fs_stat", "arguments": {"path": "ok.txt"}},
            "state": state,
            "lease": None,
            "artifacts": [],
            "result_envelope": None,
        }
        if lease_active:
            self._new_lease(owner_principal=lease_owner or self.principal_id)

    def _new_lease(self, owner_principal=None, ttl_ms=300_000):
        self.task["lease"] = {
            "lease_token": "c" * 32,
            "owner_agent": "chatgpt",
            "owner_principal_id": owner_principal or self.principal_id,
            "acquired_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": (datetime.now(timezone.utc) + timedelta(milliseconds=ttl_ms)).isoformat(),
        }

    def expire_lease(self):
        self.task["lease"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()

    def transport(self, config, body):
        self.calls.append(copy.deepcopy(body))
        assert config["key"] == KEY
        assert body["action"] == "broker_rpc"
        assert body["auth"]["principal_id"] == self.principal_id
        assert body["auth"]["agent_id"] == "chatgpt"
        assert body["auth"]["role"] == "peer"
        assert "key" not in body["auth"]
        method, params = body["method"], body["params"]

        if method == "recoverTasks":
            lease = self.task.get("lease")
            if lease and datetime.fromisoformat(lease["expires_at"]) <= datetime.now(timezone.utc):
                self.task["state"] = "stalled"
                self.task["lease"] = None
            if self.task["state"] in ("waiting_for_agent", "claimed", "running", "awaiting_result", "stalled"):
                lease = self.task.get("lease")
                active = bool(lease and datetime.fromisoformat(lease["expires_at"]) > datetime.now(timezone.utc))
                owned = bool(active and lease["owner_agent"] == "chatgpt" and lease["owner_principal_id"] == self.principal_id)
                return {"ok": True, "result": [{
                    "task_id": TASK_ID,
                    "state": self.task["state"],
                    "lease_active": active,
                    "recommended_action": "resume_with_heartbeat" if owned else "wait_for_lease_owner" if active else "claim_without_redispatch",
                }]}
            return {"ok": True, "result": []}

        if method == "getTask":
            assert params == {"task_id": TASK_ID}
            return {"ok": True, "result": copy.deepcopy(self.task)}

        if method == "claimTask":
            assert params["task_id"] == TASK_ID
            assert self.task["state"] in ("waiting_for_agent", "stalled") or (
                self.task["state"] == "queued" and self.task.get("local_gne") is True
            )
            self.task["state"] = "claimed"
            self._new_lease(ttl_ms=params["leaseTtlMs"])
            return {"ok": True, "result": copy.deepcopy(self.task)}

        if method == "startRunning":
            assert params["lease_token"] == self.task["lease"]["lease_token"]
            self.task["state"] = "running"
            return {"ok": True, "result": copy.deepcopy(self.task)}

        if method == "heartbeat":
            assert params["lease_token"] == self.task["lease"]["lease_token"]
            self._new_lease(ttl_ms=params["extendMs"])
            return {"ok": True, "result": copy.deepcopy(self.task)}

        if method == "submitResult":
            assert params["lease_token"] == self.task["lease"]["lease_token"]
            assert self.task["state"] in ("running", "awaiting_result", "claimed")
            self.task["state"] = "completed"
            self.task["result_envelope"] = {
                "ok": True,
                "summary": params["summary"],
                "data": params["data"],
            }
            self.task["artifacts"] = list(params.get("artifacts") or [])
            self.last_submit = copy.deepcopy(params)
            return {"ok": True, "result": copy.deepcopy(self.task)}

        if method == "failTask":
            assert params["lease_token"] == self.task["lease"]["lease_token"]
            self.task["state"] = "failed"
            self.task["error_envelope"] = copy.deepcopy(params["error_envelope"])
            return {"ok": True, "result": copy.deepcopy(self.task)}

        raise AssertionError(f"Unexpected Worker RPC method: {method}")


class WorkerBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "ok.txt").write_text("fixture", encoding="utf-8")
        self.roots_path = self.root / "roots.json"
        self.roots_path.write_text(json.dumps({
            "testroot": {
                "path": str(self.root),
                "access": "rw",
                "terminal": False,
                "only": [],
            }
        }), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def make_runner(self, worker, pending=None, gne=None):
        store = pending or MemoryPendingStore()
        runner = BrokerTaskRunner(
            {"key": KEY, "origin": "https://connector.test"},
            worker.transport,
            store,
            roots_path=self.roots_path,
            trusted_root_id="testroot",
            gne_adapter_root=Path(__file__).resolve().parent.parent,
            gne=gne or FakeGne(),
            local_principal_id="windows-owner:test",
            principal_bindings={
                worker.principal_id: {
                    "profile_id": "chatgpt1",
                    "allowed_roots": {"testroot": {"access": "rw", "terminal": False}},
                }
            },
        )
        return runner, store

    def test_principal_derivation_matches_server_domain_and_is_opaque(self):
        principal = derive_bridge_principal_id(KEY)
        seed = hashlib.sha256(f"personal-ai-gateway:bridge-peer-principal:v3:{KEY}:chatgpt".encode()).hexdigest()
        expected = "prin_" + hashlib.sha256(f"personal-ai-gateway:worker-principal:v3:{seed}".encode()).hexdigest()[:32]
        self.assertEqual(principal, expected)
        self.assertRegex(principal, r"^prin_[0-9a-f]{32}$")
        self.assertNotIn(KEY, principal)

    def test_end_to_end_claim_execute_checkpoint_and_submit_once(self):
        worker = FakeWorker()
        gne = FakeGne()
        runner, store = self.make_runner(worker, gne=gne)

        result = runner.tick()

        self.assertEqual(result["state"], "completed")
        self.assertEqual(worker.task["state"], "completed")
        self.assertEqual(len(gne.calls), 1)
        self.assertEqual(gne.calls[0][0], "gne_fs_stat")
        self.assertEqual(gne.calls[0][2]["actor"], "windows-owner:test")
        self.assertEqual(worker.last_submit["data"]["value"], "ran-on-windows")
        self.assertEqual(worker.last_submit["result_idempotency_key"], f"res-{TASK_ID[:16]}")
        self.assertIsNone(store.value)
        methods = [item["method"] for item in worker.calls]
        self.assertIn("claimTask", methods)
        self.assertIn("startRunning", methods)
        self.assertIn("heartbeat", methods)
        self.assertIn("submitResult", methods)

    def test_result_ready_crash_recovery_resubmits_cached_result_without_gne(self):
        worker = FakeWorker(state="running", lease_active=True)
        gne = FakeGne()
        token = worker.task["lease"]["lease_token"]
        pending = MemoryPendingStore({
            "schema": PENDING_SCHEMA,
            "task_id": TASK_ID,
            "request_sha256": "b" * 64,
            "lease_token": token,
            "operation": "gne_fs_stat",
            "state": "result_ready",
            "result_request": {
                "lease_id": token,
                "result_idempotency_key": f"res-{TASK_ID[:16]}",
                "summary": "Completed gne_fs_stat",
                "result": {"ok": True, "value": "cached"},
                "artifacts": [],
            },
        })
        runner, store = self.make_runner(worker, pending, gne)

        result = runner.tick()

        self.assertEqual(result["state"], "completed")
        self.assertEqual(worker.task["state"], "completed")
        self.assertEqual(worker.last_submit["data"], {"ok": True, "value": "cached"})
        self.assertEqual(gne.calls, [])
        self.assertIsNone(store.value)

    def test_result_ready_after_expired_lease_claims_new_lease_but_never_reexecutes(self):
        worker = FakeWorker(state="running", lease_active=True)
        worker.expire_lease()
        gne = FakeGne()
        pending = MemoryPendingStore({
            "schema": PENDING_SCHEMA,
            "task_id": TASK_ID,
            "request_sha256": "b" * 64,
            "lease_token": "c" * 32,
            "operation": "gne_fs_stat",
            "state": "result_ready",
            "result_request": {
                "lease_id": "c" * 32,
                "result_idempotency_key": f"res-{TASK_ID[:16]}",
                "summary": "Completed gne_fs_stat",
                "result": {"ok": True, "value": "cached-after-expiry"},
                "artifacts": [],
            },
        })
        runner, store = self.make_runner(worker, pending, gne)

        result = runner.tick()

        self.assertEqual(result["state"], "completed")
        self.assertEqual(worker.task["state"], "completed")
        self.assertEqual(worker.last_submit["data"]["value"], "cached-after-expiry")
        self.assertEqual(gne.calls, [])
        self.assertIn("claimTask", [item["method"] for item in worker.calls])
        self.assertIsNone(store.value)

    def test_executing_marker_without_result_fails_closed_without_replay(self):
        worker = FakeWorker(state="running", lease_active=True)
        gne = FakeGne()
        token = worker.task["lease"]["lease_token"]
        pending = MemoryPendingStore({
            "schema": PENDING_SCHEMA,
            "task_id": TASK_ID,
            "request_sha256": "b" * 64,
            "lease_token": token,
            "operation": "gne_fs_stat",
            "state": "executing",
        })
        runner, store = self.make_runner(worker, pending, gne)

        result = runner.tick()

        self.assertEqual(result["state"], "failed_no_replay")
        self.assertEqual(worker.task["state"], "failed")
        self.assertEqual(worker.task["error_envelope"]["code"], "DISPATCH_UNCERTAIN_NO_REPLAY")
        self.assertEqual(gne.calls, [])
        self.assertIsNone(store.value)

    def test_executing_marker_with_expired_lease_claims_only_to_fail_no_replay(self):
        worker = FakeWorker(state="running", lease_active=True)
        worker.expire_lease()
        gne = FakeGne()
        pending = MemoryPendingStore({
            "schema": PENDING_SCHEMA,
            "task_id": TASK_ID,
            "request_sha256": "b" * 64,
            "lease_token": "c" * 32,
            "operation": "gne_fs_stat",
            "state": "executing",
        })
        runner, store = self.make_runner(worker, pending, gne)

        result = runner.tick()

        self.assertEqual(result["state"], "failed_no_replay")
        self.assertEqual(worker.task["state"], "failed")
        self.assertEqual(worker.task["error_envelope"]["code"], "DISPATCH_UNCERTAIN_NO_REPLAY")
        self.assertEqual(gne.calls, [])
        self.assertIn("claimTask", [item["method"] for item in worker.calls])
        self.assertIsNone(store.value)

    def test_stalled_task_without_local_receipt_is_failed_not_reexecuted(self):
        worker = FakeWorker(state="stalled")
        gne = FakeGne()
        runner, store = self.make_runner(worker, gne=gne)

        result = runner.tick()

        self.assertEqual(result["state"], "failed_no_replay")
        self.assertEqual(worker.task["state"], "failed")
        self.assertEqual(worker.task["error_envelope"]["code"], "DISPATCH_UNCERTAIN_NO_REPLAY")
        self.assertEqual(gne.calls, [])
        self.assertIn("claimTask", [item["method"] for item in worker.calls])
        self.assertIsNone(store.value)

    def test_lost_submit_response_after_worker_completion_clears_receipt_without_resubmit(self):
        worker = FakeWorker(state="completed")
        worker.task["result_envelope"] = {"ok": True, "summary": "already committed", "data": {"value": "done"}}
        gne = FakeGne()
        pending = MemoryPendingStore({
            "schema": PENDING_SCHEMA,
            "task_id": TASK_ID,
            "request_sha256": "b" * 64,
            "lease_token": "c" * 32,
            "operation": "gne_fs_stat",
            "state": "result_ready",
            "result_request": {
                "lease_id": "c" * 32,
                "result_idempotency_key": f"res-{TASK_ID[:16]}",
                "summary": "already committed",
                "result": {"value": "done"},
                "artifacts": [],
            },
        })
        runner, store = self.make_runner(worker, pending, gne)

        result = runner.tick()

        self.assertEqual(result["state"], "completed")
        self.assertTrue(result["recovered"])
        self.assertEqual(gne.calls, [])
        self.assertNotIn("submitResult", [item["method"] for item in worker.calls])
        self.assertIsNone(store.value)

    def test_one_tick_executes_at_most_one_recovered_task(self):
        worker = FakeWorker()
        gne = FakeGne()
        runner, store = self.make_runner(worker, gne=gne)
        queried = []
        original_get_task = runner.broker.get_task
        runner.broker.recover_tasks = lambda: [
            {"task_id": TASK_ID, "state": "waiting_for_agent", "recommended_action": "claim_without_redispatch"},
            {"task_id": "2" * 32, "state": "waiting_for_agent", "recommended_action": "claim_without_redispatch"},
        ]
        def tracked_get_task(task_id):
            queried.append(task_id)
            return original_get_task(task_id)
        runner.broker.get_task = tracked_get_task

        result = runner.tick()

        self.assertEqual(result["state"], "completed")
        self.assertEqual(queried, [TASK_ID, TASK_ID, TASK_ID, TASK_ID])
        self.assertEqual(len(gne.calls), 1)
        self.assertIsNone(store.value)

    def test_live_lease_owned_by_another_principal_is_never_claimed_or_executed(self):
        worker = FakeWorker(state="running", lease_active=True, lease_owner="prin_" + "f" * 32)
        gne = FakeGne()
        runner, store = self.make_runner(worker, gne=gne)

        result = runner.tick()

        self.assertEqual(result["state"], "idle")
        self.assertEqual(gne.calls, [])
        self.assertNotIn("claimTask", [item["method"] for item in worker.calls])
        self.assertIsNone(store.value)

    def test_remote_broker_port_rejects_missing_conflicting_or_forged_identity(self):
        worker = FakeWorker()
        port = RemoteBrokerPort({"key": KEY, "origin": "https://connector.test"}, transport=worker.transport)

        bad_missing = copy.deepcopy(worker.task)
        bad_missing.pop("authenticated_principal_id", None)
        with self.assertRaises(BrokerAdapterError) as ctx_missing:
            port._task(bad_missing)
        self.assertEqual(ctx_missing.exception.code, "WORKER_PRINCIPAL_MISSING")

        bad_conflict = copy.deepcopy(worker.task)
        bad_conflict["authenticated_principal_json"] = '{"principal_id": "prin_' + ("f" * 32) + '"}'
        with self.assertRaises(BrokerAdapterError) as ctx_conflict:
            port._task(bad_conflict)
        self.assertEqual(ctx_conflict.exception.code, "WORKER_PRINCIPAL_MISMATCH")

        bad_forged = copy.deepcopy(worker.task)
        bad_forged["payload"]["requester_principal_id"] = "prin_" + ("e" * 32)
        with self.assertRaises(BrokerAdapterError) as ctx_forged:
            port._task(bad_forged)
        self.assertEqual(ctx_forged.exception.code, "FORGED_IDENTITY_FIELD")

    def test_queued_local_gne_claims_without_dispatch_but_ordinary_queued_does_not(self):
        worker_ordinary = FakeWorker(state="queued")
        worker_ordinary.task["local_gne"] = False
        runner_ordinary, _ = self.make_runner(worker_ordinary, gne=FakeGne())
        self.assertEqual(runner_ordinary._claim_if_available(worker_ordinary.task), (None, None))

        worker_local = FakeWorker(state="queued")
        worker_local.task["local_gne"] = True
        runner_local, _ = self.make_runner(worker_local, gne=FakeGne())
        claimed, token = runner_local._claim_if_available(worker_local.task)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["state"], "claimed")
        self.assertTrue(token)

    def test_tick_claims_and_executes_queued_local_gne_but_ignores_ordinary_queued(self):
        worker_ordinary = FakeWorker(state="queued")
        worker_ordinary.task["local_gne"] = False
        orig_transport = worker_ordinary.transport
        def transport_with_queued(config, body):
            if body.get("method") == "recoverTasks":
                return {
                    "ok": True,
                    "result": [
                        {
                            "task_id": TASK_ID,
                            "state": "queued",
                            "local_gne": worker_ordinary.task.get("local_gne", False),
                        }
                    ],
                }
            return orig_transport(config, body)

        gne_ordinary = FakeGne()
        runner_ordinary, _ = self.make_runner(worker_ordinary, gne=gne_ordinary)
        runner_ordinary.broker.transport = transport_with_queued
        self.assertEqual(runner_ordinary.tick()["state"], "idle")
        self.assertEqual(gne_ordinary.calls, [])

        worker_local = FakeWorker(state="queued")
        worker_local.task["local_gne"] = True
        orig_local_transport = worker_local.transport
        def transport_local_queued(config, body):
            if body.get("method") == "recoverTasks":
                return {"ok": True, "result": [{"task_id": TASK_ID, "state": "queued", "local_gne": True}]}
            return orig_local_transport(config, body)

        gne_local = FakeGne()
        runner_local, _ = self.make_runner(worker_local, gne=gne_local)
        runner_local.broker.transport = transport_local_queued
        result = runner_local.tick()
        self.assertEqual(result["state"], "completed")
        self.assertEqual(len(gne_local.calls), 1)

    def test_tick_denies_unbound_principal_with_zero_gne_calls(self):
        worker = FakeWorker()
        worker.task["authenticated_principal_id"] = "prin_" + ("d" * 32)
        gne = FakeGne()
        runner, _ = self.make_runner(worker, gne=gne)
        result = runner.tick()
        self.assertEqual(result["state"], "failed")
        self.assertEqual(gne.calls, [])

    def test_remote_broker_port_rejects_nested_forged_identity_and_conflicting_principals(self):
        worker = FakeWorker()
        port = RemoteBrokerPort({"key": KEY, "origin": "https://connector.test"}, transport=worker.transport)

        # Nested in context_json.payload.arguments
        nested_ctx = copy.deepcopy(worker.task)
        nested_ctx["context_json"] = json.dumps({"payload": {"arguments": {"actor": "owner"}}})
        with self.assertRaises(BrokerAdapterError) as ctx1:
            port._task(nested_ctx)
        self.assertEqual(ctx1.exception.code, "FORGED_IDENTITY_FIELD")

        # Nested in array inside payload.arguments
        nested_arr = copy.deepcopy(worker.task)
        nested_arr["payload"]["arguments"]["items"] = [{"role": "owner"}]
        with self.assertRaises(BrokerAdapterError) as ctx2:
            port._task(nested_arr)
        self.assertEqual(ctx2.exception.code, "FORGED_IDENTITY_FIELD")

        # Malformed principal JSON
        bad_json = copy.deepcopy(worker.task)
        bad_json["authenticated_principal_json"] = "{not-json"
        with self.assertRaises(BrokerAdapterError) as ctx3:
            port._task(bad_json)
        self.assertEqual(ctx3.exception.code, "INVALID_WORKER_PRINCIPAL")

        # Conflicting authenticated_principal vs authenticated_principal_json
        conflict = copy.deepcopy(worker.task)
        conflict["authenticated_principal"] = {"principal_id": worker.principal_id}
        conflict["authenticated_principal_json"] = json.dumps({"principal_id": "prin_" + ("f" * 32)})
        with self.assertRaises(BrokerAdapterError) as ctx4:
            port._task(conflict)
        self.assertEqual(ctx4.exception.code, "WORKER_PRINCIPAL_MISMATCH")

        # Valid D1 DTO with authenticated_principal_id only still passes
        valid = port._task(copy.deepcopy(worker.task))
        self.assertEqual(valid["requester_principal_id"], worker.principal_id)


if __name__ == "__main__":
    unittest.main()
