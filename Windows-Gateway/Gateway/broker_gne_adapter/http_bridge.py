from __future__ import annotations

"""HTTPS JSON client implementing BrokerPort over windows_provider_bridge /bridge."""

import hashlib
import json
from typing import Any, Callable, Mapping
import urllib.error
import urllib.request

from .adapter import canonical_json, compute_request_sha256
from .contract import (
    DEFAULT_LEASE_TTL_MS,
    BrokerAdapterError,
    BrokerPort,
    TrustedPrincipal,
)
from .normalization import normalize_artifact_ref_to_schema

_SECRET_COLUMNS = frozenset({"last_mutation_token", "authenticated_principal_json"})
_FORGED_AUTHORITY_KEYS = frozenset({"auth", "authenticated_principal", "principal_id", "role", "agent_id", "bridge_key"})


def derive_bridge_principal_id(bridge_key: str) -> str:
    """Derive stable prin_<32-hex> principal ID via domain-separated SHA-256 of BRIDGE_KEY."""
    seed = hashlib.sha256(f"personal-ai-gateway:bridge-peer-principal:v3:{bridge_key}:chatgpt".encode("utf-8")).hexdigest()
    digest = hashlib.sha256(f"personal-ai-gateway:worker-principal:v3:{seed}".encode("utf-8")).hexdigest()[:32]
    return f"prin_{digest}"


def normalize_broker_task_dto(raw_task: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize canonical D1/JS broker task DTO for GNE adapter internals."""
    out = {k: v for k, v in raw_task.items() if k not in _SECRET_COLUMNS}
    raw_auth = raw_task.get("authenticated_principal_json")
    if isinstance(raw_auth, str):
        try:
            raw_auth = json.loads(raw_auth)
        except Exception:
            raw_auth = None
    if isinstance(raw_auth, Mapping) and isinstance(raw_auth.get("principal_id"), str) and raw_auth["principal_id"]:
        out["requester_principal_id"] = raw_auth["principal_id"]
    if "payload" not in out and isinstance(out.get("context_json"), str):
        try:
            ctx = json.loads(out["context_json"])
            if isinstance(ctx, Mapping) and "payload" in ctx:
                out["payload"] = ctx["payload"]
        except Exception:
            pass
    lease = out.get("lease")
    if lease is None and out.get("lease_token"):
        lease = {
            "lease_token": out["lease_token"],
            "lease_id": out["lease_token"],
            "owner_agent": out.get("lease_owner_agent"),
            "owner_principal_id": out.get("lease_owner_principal"),
            "acquired_at": out.get("lease_acquired_at"),
            "heartbeat_at": out.get("heartbeat_at"),
            "expires_at": out.get("lease_expires_at"),
        }
    if isinstance(lease, Mapping):
        lease_copy = dict(lease)
        if "lease_token" in lease_copy and "lease_id" not in lease_copy:
            lease_copy["lease_id"] = lease_copy["lease_token"]
        elif "lease_id" in lease_copy and "lease_token" not in lease_copy:
            lease_copy["lease_token"] = lease_copy["lease_id"]
        if "owner_principal" in lease_copy and "owner_principal_id" not in lease_copy:
            lease_copy["owner_principal_id"] = lease_copy["owner_principal"]
        out["lease"] = lease_copy
    if "artifacts" in out and isinstance(out["artifacts"], list):
        out["artifacts"] = [normalize_artifact_ref_to_schema(a) for a in out["artifacts"]]
    return out


class HttpBridgeBrokerPort(BrokerPort):
    """BrokerPort client over windows_provider_bridge /bridge action=broker_rpc."""

    def __init__(
        self,
        bridge_url: str,
        *,
        bridge_key: str,
        timeout_seconds: float = 10.0,
        transport: Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]] | None = None,
    ) -> None:
        if not bridge_url.startswith("https://") and transport is None:
            raise BrokerAdapterError("INSECURE_BRIDGE_URL", "bridge_url must use https://.")
        self.bridge_url = bridge_url
        self.bridge_key = bridge_key
        self.timeout_seconds = timeout_seconds
        self._transport = transport or self._default_transport

    @staticmethod
    def _default_transport(
        url: str, headers: dict[str, str], body: bytes, timeout: float
    ) -> tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
        except (urllib.error.URLError, TimeoutError) as exc:
            raise BrokerAdapterError("BRIDGE_TIMEOUT_OR_NETWORK", f"Bridge request failed: {exc}") from exc

    def clamp_peer_auth(self, principal: TrustedPrincipal | None = None) -> dict[str, Any]:
        """Force ChatGPT peer identity derived from BRIDGE_KEY; never allow owner/gemini impersonation."""
        return {
            "principal_id": derive_bridge_principal_id(self.bridge_key),
            "agent_id": "chatgpt",
            "role": "peer",
            "auth_method": "bridge_peer_relay",
        }

    def _rpc(self, principal: TrustedPrincipal, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        forged = _FORGED_AUTHORITY_KEYS.intersection(params.keys())
        if forged:
            raise BrokerAdapterError(
                "FORGED_IDENTITY_OVERRIDE",
                f"Caller-supplied authority keys {sorted(forged)} forbidden in broker_rpc params.",
            )
        envelope = {
            "action": "broker_rpc",
            "method": method,
            "auth": self.clamp_peer_auth(principal),
            "params": dict(params),
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.bridge_key}",
        }
        status, raw_body = self._transport(
            self.bridge_url,
            headers,
            canonical_json(envelope).encode("utf-8"),
            self.timeout_seconds,
        )
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise BrokerAdapterError("BRIDGE_INVALID_JSON", f"Invalid JSON from bridge (HTTP {status}): {exc}") from exc
        if status >= 400 or not parsed.get("ok", True):
            err = parsed.get("error") if isinstance(parsed.get("error"), Mapping) else {}
            raise BrokerAdapterError(
                str(err.get("code") or f"BRIDGE_HTTP_{status}"),
                str(err.get("message") or parsed.get("message") or f"Bridge RPC {method} failed."),
            )
        result = parsed.get("result")
        if isinstance(result, Mapping) and isinstance(result.get("task"), Mapping):
            return normalize_broker_task_dto(result["task"])
        if isinstance(result, Mapping) and "task_id" in result:
            return normalize_broker_task_dto(result)
        return dict(result) if isinstance(result, Mapping) else {"result": result}

    def create_task(self, principal: TrustedPrincipal, request: Mapping[str, Any]) -> dict[str, Any]:
        return self._rpc(principal, "createTask", request)

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self._rpc(None, "getTask", {"task_id": task_id})

    def claim_task(
        self, principal: TrustedPrincipal, task_id: str, *, lease_ttl_ms: int = DEFAULT_LEASE_TTL_MS
    ) -> dict[str, Any]:
        return self._rpc(principal, "claimTask", {"task_id": task_id, "leaseTtlMs": lease_ttl_ms})

    def start_running(self, principal: TrustedPrincipal, task_id: str, lease_id: str) -> dict[str, Any]:
        return self._rpc(principal, "startRunning", {"task_id": task_id, "lease_token": lease_id})

    def heartbeat(
        self, principal: TrustedPrincipal, task_id: str, lease_id: str, *, extend_ms: int = DEFAULT_LEASE_TTL_MS
    ) -> dict[str, Any]:
        return self._rpc(principal, "heartbeat", {"task_id": task_id, "lease_token": lease_id, "extendMs": extend_ms})

    def submit_result(self, principal: TrustedPrincipal, task_id: str, result_request: Mapping[str, Any]) -> dict[str, Any]:
        payload_data = result_request.get("payload", result_request.get("result"))
        artifacts = [normalize_artifact_ref_to_schema(a) for a in result_request.get("artifacts", [])]
        payload = {
            "task_id": task_id,
            "lease_token": result_request.get("lease_token") or result_request.get("lease_id"),
            "result_idempotency_key": result_request["result_idempotency_key"],
            "summary": result_request["summary"],
            "payload": payload_data,
            "artifacts": artifacts,
        }
        return self._rpc(principal, "submitResult", payload)

    def fail_task(
        self,
        principal: TrustedPrincipal,
        task_id: str,
        error_envelope: Mapping[str, Any],
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        return self._rpc(
            principal,
            "failTask",
            {"task_id": task_id, "lease_token": lease_id, "error_envelope": dict(error_envelope)},
        )

    def cancel_task(
        self, principal: TrustedPrincipal, task_id: str, reason: str = "Cancelled by caller."
    ) -> dict[str, Any]:
        return self._rpc(principal, "cancelTask", {"task_id": task_id, "reason": reason})

    def reconcile_dispatch(
        self,
        principal: TrustedPrincipal,
        task_id: str,
        *,
        target_state: str,
        notes: str = "",
        error_envelope: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._rpc(
            principal,
            "reconcileDispatch",
            {
                "task_id": task_id,
                "target_state": target_state,
                "receipt": {"status": target_state, "notes": notes},
                "error_envelope": dict(error_envelope) if error_envelope else None,
            },
        )
