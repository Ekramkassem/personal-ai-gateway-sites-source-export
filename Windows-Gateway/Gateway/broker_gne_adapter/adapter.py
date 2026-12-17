from __future__ import annotations

"""Minimal isolated adapter connecting Stage 2 AgentTaskBroker to Gateway GNE FastMCP."""

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Callable, Mapping

from gne.dispatch import cleanup_task_resources, invoke, request_context
from gne.fastmcp_adapter import register_gne_tools

from .capability_registry import CapabilityRegistry
from .contract import (
    ALLOWED_TRANSITIONS,
    DEFAULT_LEASE_TTL_MS,
    DEFAULT_MAX_HOPS,
    HARD_MAX_HOPS,
    PEER_ALLOWED_GNE_TOOLS,
    SUPPORTED_AGENTS,
    ArtifactRef,
    BrokerAdapterError,
    BrokerPort,
    GneExecutionPort,
    GnePolicyPort,
    TaskLineage,
    TrustedPrincipal,
)

_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_PATH_RE = re.compile(r"^(?!/)(?!.*\.\.)(?!.*\\)(?![A-Za-z]:).{1,512}$")
_ALLOWED_ROLES = frozenset({"peer", "owner", "broker_system"})
MAX_ARTIFACTS_PER_RESULT = 64
MAX_ARTIFACT_BYTES = 10 * 1024 * 1024  # 10 MiB


def canonical_json(value: Any) -> str:
    """Deterministic JSON serialization matching Stage 2 canonicalJson."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_request_sha256(payload: Any) -> str:
    """Compute SHA-256 hex digest of a canonicalized request payload."""
    raw = payload if isinstance(payload, str) else canonical_json(payload)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _validate_principal(principal: TrustedPrincipal) -> None:
    if not principal.principal_id or len(principal.principal_id) > 128:
        raise BrokerAdapterError("INVALID_PRINCIPAL", "principal_id must be 1..128 chars.")
    if principal.role not in _ALLOWED_ROLES:
        raise BrokerAdapterError("FORBIDDEN_ROLE", f"Unsupported principal role: {principal.role!r}.")
    if principal.agent_id not in SUPPORTED_AGENTS:
        raise BrokerAdapterError("UNSUPPORTED_AGENT", f"Unsupported agent_id: {principal.agent_id!r}.")


def compute_artifact_sha256(
    name: str,
    *,
    data: bytes | str | None = None,
    file_path: str | Path | None = None,
    content_type: str = "application/octet-stream",
    metadata: Mapping[str, Any] | None = None,
    max_bytes: int = MAX_ARTIFACT_BYTES,
) -> ArtifactRef:
    """Compute SHA-256 digest for an in-memory payload or local file artifact."""
    if not _ARTIFACT_PATH_RE.match(name):
        raise BrokerAdapterError("INVALID_ARTIFACT_PATH", f"Unsafe or invalid artifact path: {name!r}.")
    if (data is None) == (file_path is None):
        raise BrokerAdapterError("INVALID_ARTIFACT", "Provide exactly one of data or file_path.")
    if file_path is not None:
        raw = Path(file_path).read_bytes()
    elif isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        raw = bytes(data)  # type: ignore[arg-type]
    if len(raw) > max_bytes:
        raise BrokerAdapterError(
            "ARTIFACT_TOO_LARGE",
            f"Artifact {name!r} size {len(raw)} exceeds max_bytes={max_bytes}.",
        )
    digest = hashlib.sha256(raw).hexdigest()
    return ArtifactRef(
        name=name,
        sha256=digest,
        size_bytes=len(raw),
        content_type=content_type,
        metadata=dict(metadata or {}),
    )


def validate_idempotency_key(key: str) -> str:
    if not isinstance(key, str) or not _IDEMPOTENCY_RE.match(key):
        raise BrokerAdapterError("INVALID_IDEMPOTENCY_KEY", "idempotency_key must match ^[A-Za-z0-9._:-]{1,128}$.")
    return key


def build_gne_context(principal: TrustedPrincipal, task: Mapping[str, Any]) -> dict[str, str | None]:
    """Map trusted MCP principal + broker task metadata into GNE request_context."""
    if principal.agent_id not in SUPPORTED_AGENTS:
        raise BrokerAdapterError("UNSUPPORTED_AGENT", f"Unsupported agent_id: {principal.agent_id}")
    return {
        "actor": principal.principal_id,
        "owner_agent": str(task.get("target_agent") or principal.agent_id),
        "run_id": str(task["correlation_id"]) if task.get("correlation_id") else None,
        "task_id": str(task["task_id"]) if task.get("task_id") else None,
    }


def build_child_lineage(parent_task: Mapping[str, Any], *, max_hops: int | None = None) -> TaskLineage:
    """Propagate correlation_id/root_task_id/parent_task_id and enforce max_hops."""
    parent_hops = int(parent_task.get("hop_count", 0))
    if parent_hops < 0:
        raise BrokerAdapterError("INVALID_HOP_COUNT", f"Negative parent hop_count: {parent_hops}.")
    effective_max = int(max_hops if max_hops is not None else parent_task.get("max_hops", DEFAULT_MAX_HOPS))
    if effective_max < 1 or effective_max > HARD_MAX_HOPS:
        raise BrokerAdapterError("INVALID_MAX_HOPS", f"max_hops must be between 1 and {HARD_MAX_HOPS}.")
    next_hop = parent_hops + 1
    if next_hop > effective_max:
        raise BrokerAdapterError(
            "MAX_HOPS_EXCEEDED",
            f"Hop count {next_hop} exceeds max_hops {effective_max}.",
            {"hop_count": next_hop, "max_hops": effective_max},
        )
    task_id = str(parent_task["task_id"])
    return TaskLineage(
        correlation_id=str(parent_task["correlation_id"]),
        root_task_id=str(parent_task.get("root_task_id") or task_id),
        parent_task_id=task_id,
        hop_count=next_hop,
        max_hops=effective_max,
    )


class DefaultGneExecutionAdapter(GneExecutionPort):
    """Execution adapter delegating to Gateway's existing GNE dispatch & FastMCP surface."""

    def invoke_tool(self, tool_name: str, args: Mapping[str, Any], context: Mapping[str, str | None]) -> dict[str, Any]:
        with request_context(
            actor=context.get("actor"),
            owner_agent=context.get("owner_agent"),
            run_id=context.get("run_id"),
            task_id=context.get("task_id"),
        ):
            return invoke(tool_name, dict(args))

    def cleanup_task(self, task_id: str) -> dict[str, Any]:
        return cleanup_task_resources(task_id=task_id)

    def register_tools(
        self,
        mcp: Any,
        request_context_provider: Callable[[], dict[str, str | None]] | None = None,
    ) -> list[str]:
        return register_gne_tools(mcp, request_context_provider=request_context_provider)


class GneBrokerAdapter:
    """Connects Stage 2 AgentTaskBroker semantics to Gateway GNE FastMCP."""

    def __init__(
        self,
        broker: BrokerPort,
        gne: GneExecutionPort | None = None,
        *,
        policy_guard: GnePolicyPort | None = None,
        capability_registry: CapabilityRegistry | None = None,
    ) -> None:
        self.broker = broker
        self.gne = gne or DefaultGneExecutionAdapter()
        self.policy_guard = policy_guard
        self.capability_registry = capability_registry or CapabilityRegistry()

    def create_peer_task(
        self,
        principal: TrustedPrincipal,
        *,
        target_agent: str,
        idempotency_key: str,
        payload: Mapping[str, Any],
        correlation_id: str,
        parent_task: Mapping[str, Any] | None = None,
        max_hops: int = DEFAULT_MAX_HOPS,
    ) -> dict[str, Any]:
        """Create a symmetric ChatGPT<->Gemini peer task with lineage and request_sha256."""
        _validate_principal(principal)
        if target_agent not in SUPPORTED_AGENTS:
            raise BrokerAdapterError("UNSUPPORTED_AGENT", "Both source and target must be chatgpt or gemini.")
        if not correlation_id or len(correlation_id) > 128:
            raise BrokerAdapterError("INVALID_CORRELATION_ID", "correlation_id must be 1..128 chars.")
        if principal.agent_id == target_agent:
            raise BrokerAdapterError("SELF_TARGET_FORBIDDEN", "Peer task source_agent and target_agent must differ.")
        validate_idempotency_key(idempotency_key)
        request_sha256 = compute_request_sha256(payload)

        request: dict[str, Any] = {
            "source_agent": principal.agent_id,
            "target_agent": target_agent,
            "idempotency_key": idempotency_key,
            "request_sha256": request_sha256,
            "correlation_id": correlation_id,
            "payload": dict(payload),
            "max_hops": max_hops,
        }
        if parent_task is not None:
            lineage = build_child_lineage(parent_task, max_hops=max_hops)
            request["correlation_id"] = lineage.correlation_id
            request["root_task_id"] = lineage.root_task_id
            request["parent_task_id"] = lineage.parent_task_id
            request["hop_count"] = lineage.hop_count
            request["max_hops"] = lineage.max_hops

        return self.broker.create_task(principal, request)

    def execute_with_lease(
        self,
        principal: TrustedPrincipal,
        *,
        task_id: str,
        lease_id: str,
        tool_name: str,
        args: Mapping[str, Any],
        extend_ms: int = DEFAULT_LEASE_TTL_MS,
        artifacts: list[ArtifactRef] | None = None,
        submit: bool = True,
        trusted_root_id: str | None = None,
        execution_principal: TrustedPrincipal | None = None,
    ) -> dict[str, Any]:
        """Run a GNE tool under a broker lease; optional local execution identity is separate."""
        _validate_principal(principal)
        gne_principal = execution_principal or principal
        _validate_principal(gne_principal)
        if execution_principal is not None and (
            principal.role != "peer"
            or gne_principal.role != "owner"
            or gne_principal.agent_id != principal.agent_id
        ):
            raise BrokerAdapterError(
                "LOCAL_EXECUTION_PRINCIPAL_INVALID",
                "A local owner execution principal must match the authenticated broker peer agent.",
            )
        forged = {"actor", "owner_agent", "run_id", "task_id", "authenticated_principal"}.intersection(args.keys())
        if forged:
            raise BrokerAdapterError(
                "FORGED_IDENTITY_OVERRIDE",
                f"Caller-supplied identity fields {sorted(forged)} forbidden in execute_with_lease.",
            )
        if gne_principal.role == "broker_system":
            raise BrokerAdapterError("CAPABILITY_FORBIDDEN", "broker_system has no GNE execution capabilities.")
        root_grant = None
        if trusted_root_id and hasattr(self.policy_guard, "roots"):
            root_grant = self.policy_guard.roots.get(trusted_root_id)
        if gne_principal.role == "peer" and not self.capability_registry.is_operation_allowed(
            gne_principal, tool_name, root_id=trusted_root_id, root_grant=root_grant
        ):
            raise BrokerAdapterError(
                "CAPABILITY_FORBIDDEN",
                f"Peer role cannot invoke owner-only GNE operation {tool_name!r}.",
                {"operation": tool_name, "role": gne_principal.role},
            )
        if self.policy_guard is None:
            raise BrokerAdapterError("POLICY_GUARD_MISSING", "Fail-closed: GnePolicyPort guard is required.")
        if not trusted_root_id:
            raise BrokerAdapterError("ROOT_GRANT_MISSING", "Fail-closed: trusted_root_id required with policy_guard.")
        raw_args = dict(args)
        sanitized_args = self.policy_guard.authorize(gne_principal, root_id=trusted_root_id, operation=tool_name, args=raw_args)
        if isinstance(sanitized_args, Mapping):
            args = sanitized_args
        task = self.broker.get_task(task_id)
        if task.get("state") not in ("claimed", "running", "awaiting_result"):
            raise BrokerAdapterError("INVALID_TASK_STATE", f"Cannot execute task in state {task.get('state')!r}.")
        lease = task.get("lease")
        if not lease or lease.get("lease_id") != lease_id:
            raise BrokerAdapterError("LEASE_MISMATCH", "Active lease_id does not match broker state.")
        if lease.get("owner_agent") != principal.agent_id:
            raise BrokerAdapterError("LEASE_OWNER_MISMATCH", "Principal agent_id does not own active lease.")
        lease_principal = lease.get("owner_principal_id") or lease.get("owner_principal")
        if lease_principal and lease_principal != principal.principal_id:
            raise BrokerAdapterError("LEASE_PRINCIPAL_MISMATCH", "Principal principal_id does not match lease.")
        expires_at = lease.get("expires_at")
        if expires_at:
            from datetime import datetime, timezone
            exp_dt = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            if exp_dt <= datetime.now(timezone.utc):
                raise BrokerAdapterError("LEASE_EXPIRED", "Active lease has expired.")
        if task.get("state") == "claimed":
            task = self.broker.start_running(principal, task_id, lease_id)

        self.broker.heartbeat(principal, task_id, lease_id, extend_ms=extend_ms)
        # Re-authorize immediately after broker heartbeat and before invoke to narrow TOCTOU
        # (does not eliminate TOCTOU without handle-based O_NOFOLLOW opens).
        sanitized_args = self.policy_guard.authorize(gne_principal, root_id=trusted_root_id, operation=tool_name, args=raw_args)
        if isinstance(sanitized_args, Mapping):
            args = sanitized_args
        ctx = build_gne_context(gne_principal, task)
        tool_result = self.gne.invoke_tool(tool_name, args, ctx)

        if artifacts and len(artifacts) > MAX_ARTIFACTS_PER_RESULT:
            raise BrokerAdapterError(
                "TOO_MANY_ARTIFACTS",
                f"Artifact count {len(artifacts)} exceeds max={MAX_ARTIFACTS_PER_RESULT}.",
            )
        artifact_dicts = [a.to_dict() for a in (artifacts or [])]
        for art in artifact_dicts:
            if not _ARTIFACT_PATH_RE.match(art["name"]):
                raise BrokerAdapterError("INVALID_ARTIFACT_PATH", f"Unsafe artifact path: {art['name']!r}.")
            if not _SHA256_RE.match(art["sha256"]):
                raise BrokerAdapterError("INVALID_ARTIFACT_SHA256", f"Invalid SHA-256 for artifact {art['name']}.")

        if submit:
            return self.broker.submit_result(
                principal,
                task_id,
                {
                    "lease_id": lease_id,
                    "result": tool_result,
                    "artifacts": artifact_dicts,
                },
            )
        return {"task": task, "tool_result": tool_result, "artifacts": artifact_dicts}

    def cancel_and_cleanup(
        self,
        principal: TrustedPrincipal,
        *,
        task_id: str,
        reason: str = "Cancelled by caller.",
    ) -> dict[str, Any]:
        """Cancel task in canonical broker and run task-scoped GNE resource cleanup."""
        _validate_principal(principal)
        task = self.broker.get_task(task_id)
        if principal.role == "peer" and principal.agent_id not in (task.get("source_agent"), task.get("target_agent")):
            raise BrokerAdapterError("FORBIDDEN_CANCEL", "Peer principal is neither source nor target of task.")
        cancelled_task = self.broker.cancel_task(principal, task_id, reason=reason)
        try:
            cleanup_report = self.gne.cleanup_task(task_id)
            cleanup_ok = True
            cleanup_error = None
        except Exception as exc:
            cleanup_report = {}
            cleanup_ok = False
            cleanup_error = str(exc)
        return {
            "task": cancelled_task,
            "cleanup": cleanup_report,
            "cleanup_receipt": {
                "handler_id": "gne.cleanup_task_resources",
                "ok": cleanup_ok,
                "error": cleanup_error,
            },
        }

    def reconcile_uncertain_dispatch(
        self,
        principal: TrustedPrincipal,
        *,
        task_id: str,
        target_state: str,
        notes: str = "",
        error_envelope: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Reconcile a dispatch_uncertain task without ever replaying queued/dispatching."""
        allowed = ALLOWED_TRANSITIONS["dispatch_uncertain"]
        if target_state not in allowed:
            raise BrokerAdapterError(
                "REPLAY_FORBIDDEN",
                f"dispatch_uncertain cannot transition to {target_state!r}; allowed: {sorted(allowed)}.",
            )
        return self.broker.reconcile_dispatch(
            principal,
            task_id,
            target_state=target_state,
            notes=notes,
            error_envelope=error_envelope,
        )


def register_broker_gne_tools(
    mcp: Any,
    adapter: GneBrokerAdapter,
    request_context_provider: Callable[[], dict[str, str | None]] | None = None,
) -> list[str]:
    """Disabled: raw FastMCP GNE registration must not expose unguarded tools."""
    raise BrokerAdapterError(
        "RAW_FASTMCP_UNSUPPORTED",
        "Raw FastMCP GNE registration is disabled; route through guarded GwCallGneAdapter.",
    )

