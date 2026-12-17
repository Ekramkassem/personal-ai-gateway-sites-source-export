from __future__ import annotations

"""Windows-side D1 AgentTaskBroker bridge for the guarded local GNE adapter.

The bridge is outbound-only: all broker RPC goes through the existing authenticated
POST /bridge endpoint and the existing DPAPI-protected BRIDGE_KEY. It never exposes
a listener or changes the independent Gateway V8 queue.
"""

import hashlib
import json
import os
import re
import getpass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol
from urllib.error import HTTPError

from .contract import BrokerAdapterError, TrustedPrincipal
from .gw_call_adapter import DefaultGnePolicyGuard, GwCallGneAdapter

BRIDGE_PRINCIPAL_DOMAIN = "personal-ai-gateway:bridge-peer-principal:v3:"
WORKER_PRINCIPAL_DOMAIN = "personal-ai-gateway:worker-principal:v3:"
TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ROOT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
PENDING_SCHEMA = "agent-task-gne-pending-v1"
DEFAULT_LEASE_TTL_MS = 300_000
TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})


def derive_bridge_principal_id(bridge_key: str) -> str:
    """Match the Worker server's double-SHA256, opaque ChatGPT peer principal."""
    if not isinstance(bridge_key, str) or not SHA256_RE.fullmatch(bridge_key):
        raise ValueError("BRIDGE_KEY must be a lowercase 64-character SHA-256 hex string")
    seed = hashlib.sha256(
        f"{BRIDGE_PRINCIPAL_DOMAIN}{bridge_key}:chatgpt".encode("utf-8")
    ).hexdigest()
    principal_hash = hashlib.sha256(
        f"{WORKER_PRINCIPAL_DOMAIN}{seed}".encode("utf-8")
    ).hexdigest()
    return f"prin_{principal_hash[:32]}"


def load_root_grants(path: str | Path) -> dict[str, dict[str, Any]]:
    """Load the existing owner-configured V8 roots without changing the file."""
    config_path = Path(path)
    if not config_path.is_absolute() or not config_path.is_file():
        raise BrokerAdapterError("ROOT_CONFIG_MISSING", "The existing V8 root-grants file is unavailable.")
    if config_path.stat().st_size > 16_384:
        raise BrokerAdapterError("ROOT_CONFIG_INVALID", "The V8 root-grants file exceeds its size limit.")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise BrokerAdapterError("ROOT_CONFIG_INVALID", "The V8 root-grants file is not valid JSON.") from exc
    if not isinstance(raw, dict) or not 1 <= len(raw) <= 24:
        raise BrokerAdapterError("ROOT_CONFIG_INVALID", "The V8 root-grants object has an invalid size.")
    roots: dict[str, dict[str, Any]] = {}
    for root_id, grant in raw.items():
        if not isinstance(root_id, str) or not ROOT_ID_RE.fullmatch(root_id):
            raise BrokerAdapterError("ROOT_CONFIG_INVALID", "A V8 root id is invalid.")
        if not isinstance(grant, dict) or set(grant) != {"path", "access", "terminal", "only"}:
            raise BrokerAdapterError("ROOT_CONFIG_INVALID", f"Root grant {root_id!r} has an invalid schema.")
        if grant["access"] not in ("r", "rw") or type(grant["terminal"]) is not bool:
            raise BrokerAdapterError("ROOT_CONFIG_INVALID", f"Root grant {root_id!r} has invalid permissions.")
        if not isinstance(grant["only"], list) or len(grant["only"]) > 32:
            raise BrokerAdapterError("ROOT_CONFIG_INVALID", f"Root grant {root_id!r} has an invalid exact-file list.")
        root_path = Path(grant["path"])
        if not root_path.is_absolute() or not root_path.is_dir():
            raise BrokerAdapterError("ROOT_CONFIG_INVALID", f"Root grant {root_id!r} does not resolve to a directory.")
        if grant["only"] and (grant["access"] != "r" or grant["terminal"]):
            raise BrokerAdapterError("ROOT_CONFIG_INVALID", "Exact-file grants must remain read-only.")
        roots[root_id] = {
            "path": str(root_path),
            "access": grant["access"],
            "terminal": grant["terminal"],
            "only": list(grant["only"]),
        }
    return roots


class PendingStore(Protocol):
    def load(self) -> dict[str, Any] | None: ...
    def save(self, value: Mapping[str, Any]) -> None: ...
    def clear(self) -> None: ...


class CallbackPendingStore:
    """Small adapter over the bridge's existing DPAPI load/save/clear functions."""

    def __init__(
        self,
        load: Callable[[], dict[str, Any] | None],
        save: Callable[[Mapping[str, Any]], None],
        clear: Callable[[], None],
    ) -> None:
        self._load = load
        self._save = save
        self._clear = clear

    def load(self) -> dict[str, Any] | None:
        return self._load()

    def save(self, value: Mapping[str, Any]) -> None:
        self._save(dict(value))

    def clear(self) -> None:
        self._clear()


class RemoteBrokerPort:
    """Maps Worker /bridge RPC and lease_token DTOs onto the local BrokerPort contract."""

    def __init__(self, config: Mapping[str, Any], transport: Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]]) -> None:
        self.config = dict(config)
        self.transport = transport
        self.principal = TrustedPrincipal(
            principal_id=derive_bridge_principal_id(str(self.config.get("key") or "")),
            role="peer",
            agent_id="chatgpt",
        )
        self._auth = {
            "principal_id": self.principal.principal_id,
            "agent_id": "chatgpt",
            "role": "peer",
            "auth_method": "bridge_peer_relay",
        }

    def _assert_principal(self, principal: TrustedPrincipal) -> None:
        if principal != self.principal:
            raise BrokerAdapterError("BROKER_PRINCIPAL_INVALID", "Only the server-bound ChatGPT bridge principal may mutate D1 tasks.")

    def _rpc(self, method: str, params: Mapping[str, Any]) -> Any:
        body = {"action": "broker_rpc", "auth": dict(self._auth), "method": method, "params": dict(params)}
        try:
            response = self.transport(self.config, body)
        except HTTPError as exc:
            if exc.code >= 500:
                raise OSError(f"Worker broker temporarily unavailable (HTTP {exc.code}).") from exc
            raise BrokerAdapterError(
                f"WORKER_HTTP_{exc.code}",
                f"Worker broker rejected {method} (HTTP {exc.code}).",
                {"http_status": exc.code},
            ) from exc
        if not isinstance(response, Mapping):
            raise OSError("Worker broker returned a non-object response.")
        if response.get("ok") is not True:
            error = response.get("error")
            if isinstance(error, Mapping):
                raise BrokerAdapterError(
                    str(error.get("code") or "WORKER_BROKER_ERROR"),
                    str(error.get("message") or "Worker broker rejected the request."),
                    dict(error.get("details") or {}) if isinstance(error.get("details"), Mapping) else {},
                )
            raise BrokerAdapterError("WORKER_BROKER_ERROR", "Worker broker returned an invalid error envelope.")
        if "result" not in response:
            raise OSError("Worker broker response is missing result.")
        return response["result"]

    @staticmethod
    def _task(raw: Any, expected_task_id: str | None = None) -> dict[str, Any]:
        if not isinstance(raw, Mapping):
            raise BrokerAdapterError("INVALID_WORKER_TASK", "Worker returned a non-object task DTO.")
        task = dict(raw.get("task") if isinstance(raw.get("task"), Mapping) else raw)
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
            raise BrokerAdapterError("INVALID_WORKER_TASK", "Worker task id is invalid.")
        if expected_task_id is not None and task_id != expected_task_id:
            raise BrokerAdapterError("WORKER_TASK_ID_MISMATCH", "Worker returned a different task id.")
        _forged_keys = frozenset({
            "requester_principal_id",
            "authenticated_principal_id",
            "authenticated_principal",
            "authenticated_principal_json",
            "principal_id",
            "actor",
            "owner_agent",
            "agent_id",
            "role",
            "roles",
            "source_agent",
        })

        def _scan_untrusted(node: Any, location: str, depth: int = 0, seen: set[int] | None = None) -> None:
            if depth > 32:
                raise BrokerAdapterError("INVALID_WORKER_PAYLOAD", f"Worker task {location} exceeds maximum nesting depth.")
            if isinstance(node, (Mapping, list, tuple)):
                if seen is None:
                    seen = set()
                nid = id(node)
                if nid in seen:
                    raise BrokerAdapterError("INVALID_WORKER_PAYLOAD", f"Worker task {location} contains a cyclic structure.")
                seen.add(nid)
                try:
                    if isinstance(node, Mapping):
                        for k, v in node.items():
                            if k in _forged_keys:
                                raise BrokerAdapterError(
                                    "FORGED_IDENTITY_FIELD",
                                    f"Worker task {location} contains forged identity field(s): {k}.",
                                )
                            _scan_untrusted(v, location, depth + 1, seen)
                    else:
                        for item in node:
                            _scan_untrusted(item, location, depth + 1, seen)
                finally:
                    seen.remove(nid)

        for container_name in ("payload", "context", "context_json"):
            container = task.get(container_name)
            if container_name == "context_json" and isinstance(container, str):
                try:
                    container = json.loads(container)
                except Exception as exc:
                    raise BrokerAdapterError("INVALID_WORKER_CONTEXT", "Worker context_json is invalid.") from exc
            if container is not None:
                _scan_untrusted(container, container_name)

        _prin_re = re.compile(r"^prin_[0-9a-f]{32}$")
        auth_pid = task.get("authenticated_principal_id")
        if auth_pid is not None and (not isinstance(auth_pid, str) or not _prin_re.fullmatch(auth_pid)):
            raise BrokerAdapterError("INVALID_WORKER_PRINCIPAL", "Worker authenticated_principal_id is invalid.")

        for rep_name in ("authenticated_principal", "authenticated_principal_json"):
            rep = task.get(rep_name)
            if rep is None:
                continue
            if isinstance(rep, str):
                try:
                    rep = json.loads(rep)
                except Exception as exc:
                    raise BrokerAdapterError("INVALID_WORKER_PRINCIPAL", f"Worker {rep_name} is invalid JSON.") from exc
            if not isinstance(rep, Mapping):
                raise BrokerAdapterError("INVALID_WORKER_PRINCIPAL", f"Worker {rep_name} must be an object.")
            rep_pid = rep.get("principal_id")
            if not isinstance(rep_pid, str) or not _prin_re.fullmatch(rep_pid):
                raise BrokerAdapterError("INVALID_WORKER_PRINCIPAL", f"Worker {rep_name}.principal_id is invalid.")
            if auth_pid is not None and rep_pid != auth_pid:
                raise BrokerAdapterError("WORKER_PRINCIPAL_MISMATCH", f"Worker {rep_name}.principal_id disagrees with authenticated_principal_id.")
            if auth_pid is None:
                auth_pid = rep_pid

        if not isinstance(auth_pid, str) or not _prin_re.fullmatch(auth_pid):
            raise BrokerAdapterError("WORKER_PRINCIPAL_MISSING", "Worker task DTO is missing valid canonical authenticated_principal_id.")
        existing_req_pid = task.get("requester_principal_id")
        if existing_req_pid is not None and existing_req_pid != auth_pid:
            raise BrokerAdapterError("WORKER_PRINCIPAL_MISMATCH", "Worker requester_principal_id disagrees with authenticated_principal_id.")
        task["requester_principal_id"] = auth_pid
        lease = task.get("lease")
        if lease is not None:
            if not isinstance(lease, Mapping):
                raise BrokerAdapterError("INVALID_WORKER_LEASE", "Worker lease DTO is invalid.")
            normalized_lease = dict(lease)
            token = normalized_lease.pop("lease_token", None)
            existing = normalized_lease.get("lease_id")
            if existing is not None and token is not None and existing != token:
                raise BrokerAdapterError("WORKER_LEASE_MISMATCH", "Worker lease token aliases disagree.")
            normalized_lease["lease_id"] = token if token is not None else existing
            task["lease"] = normalized_lease
        return task

    def recover_tasks(self) -> list[dict[str, Any]]:
        result = self._rpc("recoverTasks", {})
        if not isinstance(result, list):
            raise BrokerAdapterError("INVALID_RECOVERY_RESULT", "Worker recoverTasks did not return a list.")
        return [dict(item) for item in result if isinstance(item, Mapping)]

    def create_task(self, principal: TrustedPrincipal, request: Mapping[str, Any]) -> dict[str, Any]:
        self._assert_principal(principal)
        payload = request.get("payload")
        if not isinstance(payload, Mapping):
            raise BrokerAdapterError("INVALID_TASK_PAYLOAD", "create_task requires an object payload.")
        context = request.get("context")
        if context is None:
            context = {"payload": dict(payload)}
        if not isinstance(context, Mapping):
            raise BrokerAdapterError("INVALID_TASK_CONTEXT", "create_task context must be an object.")
        params: dict[str, Any] = {
            "idempotency_key": request.get("idempotency_key"),
            "target_agent": request.get("target_agent"),
            "instructions": request.get("instructions"),
            "context": dict(context),
        }
        for key in ("parent_task_id", "max_hops", "max_attempts", "correlation_id", "artifacts", "dispatch_deadline_ms", "claim_deadline_ms"):
            if key in request and request[key] is not None:
                params[key] = request[key]
        return self._task(self._rpc("createTask", params))

    def get_task(self, task_id: str) -> dict[str, Any]:
        if not TASK_ID_RE.fullmatch(task_id):
            raise BrokerAdapterError("INVALID_TASK_ID", "task_id must be 32 lowercase hex characters.")
        return self._task(self._rpc("getTask", {"task_id": task_id}), task_id)

    def claim_task(self, principal: TrustedPrincipal, task_id: str, *, lease_ttl_ms: int = DEFAULT_LEASE_TTL_MS) -> dict[str, Any]:
        self._assert_principal(principal)
        if type(lease_ttl_ms) is not int or not 5_000 <= lease_ttl_ms <= 900_000:
            raise BrokerAdapterError("INVALID_LEASE_TTL", "lease_ttl_ms must be between 5000 and 900000.")
        return self._task(
            self._rpc("claimTask", {"task_id": task_id, "leaseTtlMs": lease_ttl_ms}),
            task_id,
        )

    def start_running(self, principal: TrustedPrincipal, task_id: str, lease_id: str) -> dict[str, Any]:
        self._assert_principal(principal)
        return self._task(self._rpc("startRunning", {"task_id": task_id, "lease_token": lease_id}), task_id)

    def heartbeat(self, principal: TrustedPrincipal, task_id: str, lease_id: str, *, extend_ms: int = DEFAULT_LEASE_TTL_MS) -> dict[str, Any]:
        self._assert_principal(principal)
        return self._task(
            self._rpc("heartbeat", {"task_id": task_id, "lease_token": lease_id, "extendMs": extend_ms}),
            task_id,
        )

    def submit_result(self, principal: TrustedPrincipal, task_id: str, result_request: Mapping[str, Any]) -> dict[str, Any]:
        self._assert_principal(principal)
        lease_id = result_request.get("lease_id")
        if not isinstance(lease_id, str) or not lease_id:
            raise BrokerAdapterError("MISSING_LEASE", "A lease token is required to submit the result.")
        params = {
            "task_id": task_id,
            "lease_token": lease_id,
            "result_idempotency_key": result_request.get("result_idempotency_key"),
            "summary": result_request.get("summary"),
            "data": result_request.get("result"),
            "artifacts": list(result_request.get("artifacts") or []),
        }
        return self._task(self._rpc("submitResult", params), task_id)

    def fail_task(
        self,
        principal: TrustedPrincipal,
        task_id: str,
        error_envelope: Mapping[str, Any],
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_principal(principal)
        if not isinstance(lease_id, str) or not lease_id:
            raise BrokerAdapterError("MISSING_LEASE", "A lease token is required to fail the task.")
        error = {
            "code": str(error_envelope.get("code") or "EXECUTION_FAILED"),
            "message": str(error_envelope.get("message") or "Task failed."),
            "details": dict(error_envelope.get("details") or {}) if isinstance(error_envelope.get("details"), Mapping) else {},
        }
        return self._task(
            self._rpc("failTask", {"task_id": task_id, "lease_token": lease_id, "error_envelope": error}),
            task_id,
        )

    def cancel_task(self, principal: TrustedPrincipal, task_id: str, reason: str = "Cancelled by caller.") -> dict[str, Any]:
        self._assert_principal(principal)
        return self._task(self._rpc("cancelTask", {"task_id": task_id, "reason": reason}), task_id)

    def reconcile_dispatch(
        self,
        principal: TrustedPrincipal,
        task_id: str,
        *,
        target_state: str,
        notes: str = "",
        error_envelope: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._assert_principal(principal)
        receipt: dict[str, Any] = {"notes": notes}
        params: dict[str, Any] = {"task_id": task_id, "target_state": target_state, "receipt": receipt}
        if error_envelope is not None:
            params["error_envelope"] = dict(error_envelope)
        return self._task(self._rpc("reconcileDispatch", params), task_id)


class BrokerTaskRunner:
    """At-most-once local execution runner. One task maximum per tick."""

    def __init__(
        self,
        config: Mapping[str, Any],
        transport: Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]],
        pending_store: PendingStore,
        *,
        roots_path: str | Path,
        trusted_root_id: str = "user",
        gne_adapter_root: str | Path | None = None,
        gne: Any = None,
        lease_ttl_ms: int = DEFAULT_LEASE_TTL_MS,
        local_principal_id: str | None = None,
        principal_bindings: Mapping[str, Any] | None = None,
    ) -> None:
        self.config = dict(config)
        self.pending_store = pending_store
        self.broker = RemoteBrokerPort(self.config, transport)
        self.principal = self.broker.principal
        local_id = local_principal_id or f"windows-owner:{getpass.getuser()}"
        self.execution_principal = TrustedPrincipal(principal_id=local_id, role="owner", agent_id="chatgpt")
        self.trusted_root_id = trusted_root_id
        self.lease_ttl_ms = lease_ttl_ms
        if gne_adapter_root is not None:
            adapter_path = str(Path(gne_adapter_root).resolve())
            if adapter_path not in os.sys.path:
                os.sys.path.insert(0, adapter_path)
        roots = load_root_grants(roots_path)
        if trusted_root_id not in roots:
            raise BrokerAdapterError("ROOT_GRANT_DENIED", f"Configured local root {trusted_root_id!r} is not present.")
        self.adapter = GwCallGneAdapter(
            self.broker,
            gne=gne,
            policy_guard=DefaultGnePolicyGuard(roots),
            principal_bindings=principal_bindings,
        )

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def _owned_lease_token(self, task: Mapping[str, Any]) -> str | None:
        lease = task.get("lease")
        if not isinstance(lease, Mapping):
            return None
        if lease.get("owner_agent") != "chatgpt" or lease.get("owner_principal_id") != self.principal.principal_id:
            return None
        token = lease.get("lease_id")
        if not isinstance(token, str) or not token:
            return None
        expires = lease.get("expires_at")
        if isinstance(expires, str):
            try:
                parsed = datetime.fromisoformat(expires.replace("Z", "+00:00"))
                if parsed.tzinfo is None or parsed <= self._now():
                    return None
            except ValueError:
                return None
        else:
            return None
        return token

    def _claim_if_available(self, task: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        state = task.get("state")
        if state == "claimed":
            token = self._owned_lease_token(task)
            return (dict(task), token) if token else (None, None)
        if state in ("waiting_for_agent", "stalled") or (state == "queued" and task.get("local_gne") is True):
            claimed = self.broker.claim_task(self.principal, str(task["task_id"]), lease_ttl_ms=self.lease_ttl_ms)
            return claimed, self._owned_lease_token(claimed)
        return None, None

    def _save_executing(self, task: Mapping[str, Any], lease_token: str) -> dict[str, Any]:
        payload = task.get("payload")
        operation = payload.get("operation") if isinstance(payload, Mapping) else None
        pending = {
            "schema": PENDING_SCHEMA,
            "task_id": task["task_id"],
            "request_sha256": task.get("request_sha256"),
            "lease_token": lease_token,
            "operation": operation,
            "state": "executing",
            "started_at": self._now().isoformat().replace("+00:00", "Z"),
        }
        self.pending_store.save(pending)
        return pending

    def _checkpoint_result(self, pending: Mapping[str, Any], result_request: Mapping[str, Any]) -> None:
        ready = dict(pending)
        ready["state"] = "result_ready"
        ready["result_request"] = dict(result_request)
        ready["result_saved_at"] = self._now().isoformat().replace("+00:00", "Z")
        self.pending_store.save(ready)

    def _fail_uncertain(self, task: Mapping[str, Any], lease_token: str, reason: str) -> dict[str, Any]:
        task_id = str(task["task_id"])
        error = {
            "code": "DISPATCH_UNCERTAIN_NO_REPLAY",
            "message": "A previous execution may have started but no durable result was checkpointed; automatic replay is forbidden.",
            "details": {"reason": reason},
        }
        failed = self.broker.fail_task(self.principal, task_id, error, lease_id=lease_token)
        return {"state": "failed_no_replay", "task_id": task_id, "task_state": failed.get("state")}

    def _resume_pending(self, pending: Mapping[str, Any]) -> dict[str, Any]:
        if pending.get("schema") != PENDING_SCHEMA or not TASK_ID_RE.fullmatch(str(pending.get("task_id") or "")):
            raise BrokerAdapterError("PENDING_RECEIPT_INVALID", "The encrypted pending task receipt has an invalid schema.")
        task_id = str(pending["task_id"])
        task = self.broker.get_task(task_id)
        state = task.get("state")
        if state in TERMINAL_STATES:
            self.pending_store.clear()
            return {"state": state, "task_id": task_id, "recovered": True}

        # Reconcile the D1 lease first. Expired leases are swept by recoverTasks.
        token = self._owned_lease_token(task)
        if token is None and state in ("waiting_for_agent", "stalled"):
            task, token = self._claim_if_available(task)
        if token is None:
            return {"state": "waiting_for_lease_owner", "task_id": task_id}

        if pending.get("state") == "executing":
            result = self._fail_uncertain(task, token, "crash_after_execution_marker_before_result_checkpoint")
            self.pending_store.clear()
            return result

        if pending.get("state") != "result_ready" or not isinstance(pending.get("result_request"), Mapping):
            raise BrokerAdapterError("PENDING_RECEIPT_INVALID", "The encrypted pending result is missing or malformed.")

        result_request = dict(pending["result_request"])
        result_request["lease_id"] = token
        try:
            completed = self.broker.submit_result(self.principal, task_id, result_request)
        except BrokerAdapterError as exc:
            if exc.code in {"WORKER_HTTP_409", "LEASE_EXPIRED", "LEASE_MISMATCH", "LEASE_NOT_ACTIVE"}:
                # recoverTasks sweeps expired leases. Claim a fresh lease only to
                # submit the cached result; never call GNE again.
                summaries = self.broker.recover_tasks()
                task = self.broker.get_task(task_id)
                if task.get("state") in ("waiting_for_agent", "stalled"):
                    task, new_token = self._claim_if_available(task)
                    if new_token:
                        result_request["lease_id"] = new_token
                        completed = self.broker.submit_result(self.principal, task_id, result_request)
                    else:
                        return {"state": "result_ready_waiting_for_lease", "task_id": task_id}
                else:
                    return {"state": "result_ready_unconfirmed", "task_id": task_id, "error": exc.code}
            else:
                return {"state": "result_ready_unconfirmed", "task_id": task_id, "error": exc.code}
        self.pending_store.clear()
        return {"state": "completed", "task_id": task_id, "task_state": completed.get("state"), "recovered": True}

    def tick(self) -> dict[str, Any]:
        try:
            summaries = self.broker.recover_tasks()  # also sweeps expired D1 leases
            pending = self.pending_store.load()
            if pending:
                return self._resume_pending(pending)

            for summary in summaries:
                task_id = summary.get("task_id")
                if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
                    continue
                if summary.get("recommended_action") == "wait_for_lease_owner":
                    continue
                task = self.broker.get_task(task_id)
                state = task.get("state")
                if state in TERMINAL_STATES:
                    continue
                if state in ("running", "awaiting_result"):
                    token = self._owned_lease_token(task)
                    if token:
                        result = self._fail_uncertain(task, token, "active_task_without_local_execution_receipt")
                        return result
                    continue
                if state == "stalled":
                    # A stalled task may have run before its lease expired. Without
                    # a DPAPI result/execution receipt, claim only to fail closed.
                    claimed, token = self._claim_if_available(task)
                    if claimed is not None and token is not None:
                        return self._fail_uncertain(claimed, token, "stalled_task_without_local_execution_receipt")
                    continue
                claimed, token = self._claim_if_available(task)
                if claimed is None or token is None:
                    continue
                pending = self._save_executing(claimed, token)
                try:
                    receipt = self.adapter.execute_broker_task(
                        self.principal,
                        task_id=task_id,
                        lease_id=token,
                        trusted_root_id=self.trusted_root_id,
                        execution_principal=self.execution_principal,
                        result_checkpoint=lambda value: self._checkpoint_result(pending, value),
                        extend_ms=self.lease_ttl_ms,
                        submit=False,
                    )
                except BrokerAdapterError as exc:
                    # Validation/policy failures occur before execution or are
                    # already converted to a terminal failed receipt by the adapter.
                    current = self.broker.get_task(task_id)
                    if current.get("state") in TERMINAL_STATES:
                        self.pending_store.clear()
                        return {"state": current.get("state"), "task_id": task_id, "error": exc.code}
                    failed = self.broker.fail_task(
                        self.principal,
                        task_id,
                        {"code": exc.code, "message": str(exc), "details": dict(exc.details)},
                        lease_id=token,
                    )
                    self.pending_store.clear()
                    return {"state": "failed", "task_id": task_id, "task_state": failed.get("state"), "error": exc.code}
                except Exception as exc:
                    # Keep the executing marker. Next tick fails closed; no replay.
                    return {"state": "execution_uncertain", "task_id": task_id, "error": type(exc).__name__}

                if receipt.get("status") == "failed":
                    self.pending_store.clear()
                    return {"state": "failed", "task_id": task_id, "receipt": receipt}
                ready = self.pending_store.load()
                if not ready or ready.get("state") != "result_ready":
                    return {"state": "execution_uncertain", "task_id": task_id, "error": "result_checkpoint_missing"}
                return self._resume_pending(ready)

            return {"state": "idle"}
        except BrokerAdapterError as exc:
            return {"state": "broker_error", "error": exc.code}
        except Exception as exc:
            return {"state": "offline", "error": type(exc).__name__}
