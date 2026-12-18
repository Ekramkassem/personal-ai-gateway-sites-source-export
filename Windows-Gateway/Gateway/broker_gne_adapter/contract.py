from __future__ import annotations

"""Stage 2 AgentTaskBroker <-> GNE FastMCP interface contract.

D1 remains canonical broker state, Queue is wake-only, CUA is Gemini
wake/dispatch ack only, and GNE is the execution/capability adapter.
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

SCHEMA_VERSION = "2.0.0-stage2-draft"
SUPPORTED_AGENTS = ("chatgpt", "gemini")
DEFAULT_MAX_HOPS = 4
HARD_MAX_HOPS = 8
DEFAULT_LEASE_TTL_MS = 30_000

PEER_ALLOWED_GNE_TOOLS = frozenset({
    "gne_host_capabilities",
    "gne_fs_read",
    "gne_fs_read_multi",
    "gne_fs_list",
    "gne_fs_stat",
    "gne_coding_project_discover",
    "gne_coding_task_classify",
    "gne_coding_plan_build",
    "gne_coding_session_status",
})

TASK_STATES = (
    "queued",
    "dispatching",
    "waiting_for_agent",
    "claimed",
    "running",
    "awaiting_result",
    "completed",
    "failed",
    "cancelled",
    "stalled",
    "dispatch_uncertain",
)

TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"dispatching", "claimed", "cancelled", "failed"}),
    "dispatching": frozenset({"waiting_for_agent", "dispatch_uncertain", "failed", "cancelled"}),
    "waiting_for_agent": frozenset({"claimed", "stalled", "cancelled", "failed"}),
    "claimed": frozenset({"running", "stalled", "cancelled", "failed"}),
    "running": frozenset({"awaiting_result", "completed", "stalled", "cancelled", "failed"}),
    "awaiting_result": frozenset({"completed", "stalled", "cancelled", "failed"}),
    "stalled": frozenset({"queued", "claimed", "cancelled", "failed"}),
    # dispatch_uncertain NEVER transitions to queued or dispatching (no-replay invariant).
    "dispatch_uncertain": frozenset({"waiting_for_agent", "claimed", "completed", "failed", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}


class BrokerAdapterError(RuntimeError):
    """Structured error raised by the broker-GNE adapter."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


@dataclass(frozen=True)
class TrustedPrincipal:
    """Authenticated principal bound at the MCP auth edge."""

    principal_id: str
    role: str
    agent_id: str
    session_id: str | None = None


@dataclass(frozen=True)
class TaskLineage:
    """Correlation, root/parent, and hop-count tracking."""

    correlation_id: str
    root_task_id: str
    parent_task_id: str | None
    hop_count: int
    max_hops: int = DEFAULT_MAX_HOPS


@dataclass(frozen=True)
class LeaseState:
    """Active lease metadata owned by the canonical broker."""

    lease_id: str
    owner_agent: str
    acquired_at: str
    expires_at: str


@dataclass(frozen=True)
class DispatchReceipt:
    """CUA wake/dispatch acknowledgement receipt (no payload/OCR)."""

    dispatch_id: str
    adapter_id: str
    outcome: str  # e.g. "acked", "uncertain", "error"
    window_identity: dict[str, Any] | None = None
    notes: str = ""
    recorded_at: str | None = None


@dataclass(frozen=True)
class ArtifactRef:
    """Structured artifact reference with SHA-256 integrity digest."""

    name: str
    sha256: str
    size_bytes: int
    content_type: str = "application/octet-stream"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "content_type": self.content_type,
            "metadata": dict(self.metadata),
        }


@runtime_checkable
class BrokerPort(Protocol):
    """Port to the canonical D1-backed AgentTaskBroker."""

    def create_task(self, principal: TrustedPrincipal, request: Mapping[str, Any]) -> dict[str, Any]: ...
    def get_task(self, task_id: str) -> dict[str, Any]: ...
    def claim_task(self, principal: TrustedPrincipal, task_id: str, *, lease_ttl_ms: int = DEFAULT_LEASE_TTL_MS) -> dict[str, Any]: ...
    def start_running(self, principal: TrustedPrincipal, task_id: str, lease_id: str) -> dict[str, Any]: ...
    def heartbeat(self, principal: TrustedPrincipal, task_id: str, lease_id: str, *, extend_ms: int = DEFAULT_LEASE_TTL_MS) -> dict[str, Any]: ...
    def submit_result(self, principal: TrustedPrincipal, task_id: str, result_request: Mapping[str, Any]) -> dict[str, Any]: ...
    def fail_task(self, principal: TrustedPrincipal, task_id: str, error_envelope: Mapping[str, Any], lease_id: str | None = None) -> dict[str, Any]: ...
    def cancel_task(self, principal: TrustedPrincipal, task_id: str, reason: str = "Cancelled by caller.") -> dict[str, Any]: ...
    def reconcile_dispatch(self, principal: TrustedPrincipal, task_id: str, *, target_state: str, notes: str = "", error_envelope: Mapping[str, Any] | None = None) -> dict[str, Any]: ...


@runtime_checkable
class CuaWakePort(Protocol):
    """Port to CUA wake/dispatch ack only (never carries payloads or OCR)."""

    def wake_and_ack(self, wake_envelope: Mapping[str, Any]) -> DispatchReceipt: ...


@runtime_checkable
class GneExecutionPort(Protocol):
    """Port to the Gateway GNE execution/capability surface."""

    def invoke_tool(self, tool_name: str, args: Mapping[str, Any], context: Mapping[str, str | None]) -> dict[str, Any]: ...
    def cleanup_task(self, task_id: str) -> dict[str, Any]: ...
    def register_tools(self, mcp: Any, request_context_provider: Callable[[], dict[str, str | None]] | None = None) -> list[str]: ...


@runtime_checkable
class GnePolicyPort(Protocol):
    """Injectable policy guard boundary (mirrors Gateway V8 GnePolicyGuard)."""

    def authorize(
        self,
        principal: TrustedPrincipal,
        *,
        root_id: str,
        operation: str,
        args: Mapping[str, Any],
    ) -> None: ...


@runtime_checkable
class ArtifactSpillPort(Protocol):
    """Injectable spill/store port for results exceeding 32 KiB."""

    def spill(
        self,
        task_id: str,
        payload_bytes: bytes,
        *,
        content_type: str = "application/json",
    ) -> ArtifactRef: ...
