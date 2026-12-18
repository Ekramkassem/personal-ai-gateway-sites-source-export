from __future__ import annotations

"""Isolated gw_call -> GNE execution adapter prototype.

Accepts the Connector Meta-RPC `gw_call` operation envelope, enforces trusted
principal/role boundaries and full V8 root-grant policy, maps allowlisted GNE
operations into GneExecutionPort under BrokerPort lifecycle control, and returns
a normalized GwJobReceipt.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping
import unicodedata

from gne.dispatch import DISPATCH

from .adapter import (
    GneBrokerAdapter,
    _validate_principal,
    canonical_json,
    compute_request_sha256,
    validate_idempotency_key,
)
from .capability_registry import CapabilityRegistry, parse_principal_bindings
from .contract import (
    DEFAULT_MAX_HOPS,
    PEER_ALLOWED_GNE_TOOLS,
    ArtifactRef,
    ArtifactSpillPort,
    BrokerAdapterError,
    BrokerPort,
    GneExecutionPort,
    GnePolicyPort,
    TrustedPrincipal,
)
from .normalization import normalize_artifact_ref_to_schema

_FORGED_KEYS = frozenset({"actor", "owner_agent", "run_id", "task_id", "authenticated_principal"})

TERMINAL_GNE_TOOLS = frozenset({
    "gne_term_start",
    "gne_term_interact",
    "gne_term_read",
    "gne_term_list",
    "gne_term_terminate",
})

GW_JOB_STATES = frozenset({
    "queued",
    "running",
    "completed",
    "failed",
    "cancelled",
    "dispatch_uncertain",
})

MAX_INLINE_RESULT_BYTES = 32 * 1024  # 32 KiB

_ROOT_ID_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_DENIED_COMPONENTS = frozenset({
    "credentials", "credential", "secrets", "secret", "auth",
    "password", "passwords", "tokens", "token", "node_modules", "__pycache__",
})
_DENIED_PREFIXES = ("credential", "secret", "password", "token", "auth.")
_DENY_SUFFIX = frozenset({".dpapi", ".pem", ".pfx", ".p12", ".key", ".kdbx", ".ppk"})
_WIN_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_PROTECTED_DIRS: tuple[Path, ...] = tuple(
    p for p in (
        _REPO_ROOT / "Gateway",
        _REPO_ROOT / "Logs",
        _REPO_ROOT / "Config",
        _REPO_ROOT / "OwnerPolicy",
        _REPO_ROOT / "RemoteCollaboration",
        _REPO_ROOT / "gemini-connector",
        Path(sys.prefix).resolve(),
        Path(sys.base_prefix).resolve(),
        (Path(os.environ["LOCALAPPDATA"]) / "PersonalAIGateway") if os.environ.get("LOCALAPPDATA") else None,
    ) if p is not None
)
_WRITE_OPS = frozenset({"gne_fs_write", "gne_fs_edit_block", "gne_fs_move", "gne_fs_undo"})
_PATH_ARG_KEYS = ("path", "source", "destination", "root", "cwd", "project_root")


def _validate_v8_relative_path(raw_path: str, *, allow_empty: bool = False) -> str:
    if raw_path == "" and allow_empty:
        return ""
    if not isinstance(raw_path, str) or not (1 <= len(raw_path) <= 512) or "\\" in raw_path or ":" in raw_path:
        raise BrokerAdapterError("INVALID_PATH", f"Unsafe or non-relative path (drive/UNC/device forbidden): {raw_path!r}.")
    parts = raw_path.split("/")
    if len(parts) > 24:
        raise BrokerAdapterError("INVALID_PATH", f"Path depth exceeds 24: {raw_path!r}.")
    for part in parts:
        low = part.casefold()
        if (
            not part
            or part in (".", "..")
            or part.endswith((" ", "."))
            or len(part) > 150
            or any(unicodedata.category(ch).startswith("C") or ch in '<>"|?*' for ch in part)
        ):
            raise BrokerAdapterError("INVALID_PATH", f"Invalid path component {part!r} in {raw_path!r}.")
        if (
            part.split(".")[0].upper() in _WIN_RESERVED
            or (part.startswith(".") and low not in (".gitignore", ".gitattributes"))
            or low in _DENIED_COMPONENTS
            or low.startswith(_DENIED_PREFIXES)
            or Path(part).suffix.casefold() in _DENY_SUFFIX
        ):
            raise BrokerAdapterError("SENSITIVE_PATH_DENIED", f"Access denied to protected/sensitive path: {raw_path!r}.")
    return "/".join(parts)


def _check_segment_no_reparse(cur: Path, label: str) -> None:
    if cur.is_symlink():
        raise BrokerAdapterError("PATH_ESCAPE_DENIED", f"Symlink segment forbidden: {label!r}.")
    try:
        st = cur.lstat()
        if getattr(st, "st_file_attributes", 0) & 1024:
            raise BrokerAdapterError("PATH_ESCAPE_DENIED", f"Windows reparse point forbidden: {label!r}.")
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise BrokerAdapterError("PATH_STAT_FAILED", f"lstat failed on {label!r}: {exc}") from exc


def _validate_root_no_reparse(raw_root: str) -> Path:
    abs_root = Path(os.path.abspath(raw_root))
    cur = Path(abs_root.anchor) if abs_root.anchor else Path(".")
    for part in abs_root.parts:
        if part == abs_root.anchor:
            continue
        cur = cur / part
        _check_segment_no_reparse(cur, part)
    return abs_root.resolve()


def _resolve_safe_under_root(root_path: Path, norm_rel: str) -> Path:
    cur = root_path
    if norm_rel:
        for seg in norm_rel.split("/"):
            cur = cur / seg
            _check_segment_no_reparse(cur, seg)
    resolved = cur.resolve()
    if not resolved.is_relative_to(root_path):
        raise BrokerAdapterError("PATH_ESCAPE_DENIED", f"Resolved path escapes root: {norm_rel!r}.")
    return resolved


class DefaultGnePolicyGuard:
    """Fail-closed policy guard mirroring Gateway V8 root grants & denylists."""

    def __init__(self, allowed_roots: Mapping[str, Mapping[str, Any]]) -> None:
        self.allowed_roots = {k: dict(v) for k, v in allowed_roots.items()}

    def authorize(
        self,
        principal: TrustedPrincipal,
        *,
        root_id: str,
        operation: str,
        args: Mapping[str, Any],
    ) -> dict[str, Any]:
        if principal.role == "broker_system":
            raise BrokerAdapterError("CAPABILITY_FORBIDDEN", "broker_system has no GNE execution capabilities.")
        if not isinstance(root_id, str) or not _ROOT_ID_RE.fullmatch(root_id) or root_id not in self.allowed_roots:
            raise BrokerAdapterError("ROOT_GRANT_DENIED", f"Untrusted or missing root_id grant: {root_id!r}.")

        grant = self.allowed_roots[root_id]
        root_path = _validate_root_no_reparse(str(grant["path"]))
        access = grant.get("access", "r")
        terminal_ok = bool(grant.get("terminal", False))
        only = list(grant.get("only") or [])

        if operation in _WRITE_OPS and access != "rw":
            raise BrokerAdapterError("ROOT_READ_ONLY", f"Root {root_id!r} is read-only; cannot run {operation!r}.")
        if (operation in TERMINAL_GNE_TOOLS or operation.startswith("gne_process_")) and not terminal_ok:
            raise BrokerAdapterError("TERMINAL_FORBIDDEN", f"Root {root_id!r} does not grant terminal access.")
        if operation == "gne_fs_undo":
            raise BrokerAdapterError("UNDO_TARGET_UNRESOLVED", "gne_fs_undo denied without resolved ledger target.")
        if operation == "gne_fs_list" and principal.role == "peer":
            if args.get("follow_symlinks") or args.get("include_hidden"):
                raise BrokerAdapterError("FS_FLAG_FORBIDDEN", "Peer cannot enable follow_symlinks or include_hidden.")
        if operation == "gne_search_start":
            if args.get("rg_path") is not None:
                raise BrokerAdapterError("RG_PATH_FORBIDDEN", "Caller-supplied rg_path is forbidden.")
            if args.get("no_ignore"):
                raise BrokerAdapterError("SEARCH_FLAG_FORBIDDEN", "no_ignore=True is forbidden.")
            if principal.role == "peer" and (args.get("hidden") or args.get("follow_symlinks")):
                raise BrokerAdapterError("SEARCH_FLAG_FORBIDDEN", "Peer cannot enable hidden or follow_symlinks.")
        if operation == "gne_term_start":
            exe = str(args.get("executable") or "")
            if not re.fullmatch(r"[A-Za-z]:[\\/].{1,500}\.exe", exe, re.I) or any(unicodedata.category(ch).startswith("C") for ch in exe) or ":" in exe[2:]:
                raise BrokerAdapterError("INVALID_EXECUTABLE", f"Invalid terminal executable: {exe!r}.")

        sanitized = dict(args)
        allow_empty = operation in ("gne_fs_list", "gne_term_start")

        def _rewrite(raw_path: str) -> str:
            norm_rel = _validate_v8_relative_path(raw_path, allow_empty=allow_empty)
            if only and norm_rel not in only:
                raise BrokerAdapterError("ONLY_ALLOWLIST_DENIED", f"Path {norm_rel!r} not in root {root_id!r} only-list.")
            resolved = _resolve_safe_under_root(root_path, norm_rel)
            if operation in _WRITE_OPS:
                protected = list(_PROTECTED_DIRS) + [
                    root_path / name
                    for name in ("Gateway", "Logs", "Config", "OwnerPolicy", "RemoteCollaboration", "gemini-connector")
                ]
                for pdir in protected:
                    if resolved == pdir or resolved.is_relative_to(pdir):
                        raise BrokerAdapterError("PROTECTED_WRITE_DENIED", f"Write denied to protected dir: {raw_path!r}.")
            return str(resolved)

        for k in _PATH_ARG_KEYS:
            if k in sanitized and sanitized[k] is not None:
                sanitized[k] = _rewrite(str(sanitized[k]))
        if operation == "gne_fs_read_multi" or ("paths" in sanitized and sanitized["paths"] is not None):
            raw_paths = sanitized.get("paths")
            if not isinstance(raw_paths, (list, tuple)):
                raise BrokerAdapterError(
                    "INVALID_PATHS_TYPE",
                    f"paths must be a list or tuple, got {type(raw_paths).__name__}.",
                )
            rewritten_items: list[Any] = []
            for item in raw_paths:
                if isinstance(item, (str, os.PathLike)):
                    rewritten_items.append(_rewrite(os.fspath(item)))
                elif isinstance(item, Mapping) and isinstance(item.get("path"), (str, os.PathLike)):
                    item_copy = dict(item)
                    item_copy["path"] = _rewrite(os.fspath(item_copy["path"]))
                    rewritten_items.append(item_copy)
                else:
                    raise BrokerAdapterError(
                        "INVALID_PATHS_ITEM",
                        f"Unsupported paths element: {type(item).__name__}.",
                    )
            sanitized["paths"] = rewritten_items
        return sanitized


@dataclass(frozen=True)
class GwJobReceipt:
    """Normalized async job receipt/status shape for gw_call / gw_job_status."""

    task_id: str
    correlation_id: str
    status: str
    hop_count: int = 0
    max_hops: int = DEFAULT_MAX_HOPS
    result_envelope: dict[str, Any] | None = None
    error_envelope: dict[str, Any] | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "correlation_id": self.correlation_id,
            "status": self.status,
            "hop_count": self.hop_count,
            "max_hops": self.max_hops,
            "result_envelope": self.result_envelope,
            "error_envelope": self.error_envelope,
            "artifacts": list(self.artifacts),
        }


def _reject_forged_identity_fields(mapping: Mapping[str, Any], location: str) -> None:
    forged = _FORGED_KEYS.intersection(mapping.keys())
    if forged:
        raise BrokerAdapterError(
            "FORGED_IDENTITY_OVERRIDE",
            f"Caller-supplied identity fields {sorted(forged)} forbidden in {location}.",
            {"forged_keys": sorted(forged), "location": location},
        )


def _map_error_envelope(exc: BrokerAdapterError) -> dict[str, Any]:
    return {
        "code": exc.code,
        "message": str(exc),
        "retryable": False,
        "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": "adapter",
        "details": dict(exc.details),
    }


def _sanitize_peer_fs_output(obj: Any, root_path: Path) -> Any:
    """Strip symlink_target, reject reparse/symlink entries, and relativize host paths for peers."""
    if isinstance(obj, list):
        return [_sanitize_peer_fs_output(item, root_path) for item in obj]
    if isinstance(obj, Mapping):
        if obj.get("is_symlink") or obj.get("is_reparse"):
            raise BrokerAdapterError("PATH_ESCAPE_DENIED", "Reparse/symlink entry forbidden in peer output.")
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "symlink_target":
                continue
            if k in ("path", "root") and isinstance(v, str):
                try:
                    p = Path(v).resolve()
                    if p.is_relative_to(root_path):
                        rel = p.relative_to(root_path).as_posix()
                        out[k] = rel if rel else "."
                    else:
                        out[k] = v
                except OSError:
                    out[k] = v
            else:
                out[k] = _sanitize_peer_fs_output(v, root_path)
        return out
    return obj


class GwCallGneAdapter:
    """Focused gw_call -> GNE execution adapter (no broker storage, no Connector wiring)."""

    def __init__(
        self,
        broker: BrokerPort,
        gne: GneExecutionPort | None = None,
        *,
        policy_guard: GnePolicyPort | None = None,
        spill_port: ArtifactSpillPort | None = None,
        principal_bindings: Mapping[str, Any] | None = None,
    ) -> None:
        self.capability_registry = CapabilityRegistry(
            principal_bindings=parse_principal_bindings(principal_bindings)
        )
        self.core = GneBrokerAdapter(
            broker,
            gne=gne,
            policy_guard=policy_guard,
            capability_registry=self.capability_registry,
        )
        self.policy_guard = policy_guard
        self.spill_port = spill_port

    def _assert_tool_allowed(
        self,
        principal: TrustedPrincipal,
        operation: str,
        *,
        root_id: str | None = None,
        requester_principal_id: str | None = None,
    ) -> None:
        if principal.role == "broker_system":
            raise BrokerAdapterError("CAPABILITY_FORBIDDEN", "broker_system has no GNE execution capabilities.")
        if operation not in DISPATCH:
            raise BrokerAdapterError("UNSUPPORTED_OPERATION", f"Operation {operation!r} is not in GNE DISPATCH.")
        if principal.role == "peer" and not self.capability_registry.is_operation_allowed(
            principal,
            operation,
            root_id=root_id,
            requester_principal_id=requester_principal_id,
        ):
            raise BrokerAdapterError(
                "CAPABILITY_FORBIDDEN",
                f"Peer role cannot invoke owner-only GNE operation {operation!r}.",
                {"operation": operation, "role": principal.role},
            )

    def handle_gw_call(
        self,
        principal: TrustedPrincipal,
        envelope: Mapping[str, Any],
        *,
        execute_now: bool = False,
        task_id: str | None = None,
        lease_id: str | None = None,
        trusted_root_id: str | None = None,
    ) -> dict[str, Any]:
        """Accept a gw_call envelope, enforce trust/policy boundaries, and return GwJobReceipt."""
        _validate_principal(principal)
        _reject_forged_identity_fields(envelope, "envelope")

        operation = str(envelope.get("operation") or "")
        args = envelope.get("arguments") or {}
        if not isinstance(args, Mapping):
            raise BrokerAdapterError("INVALID_ARGUMENTS", "gw_call arguments must be an object.")
        _reject_forged_identity_fields(args, "arguments")
        self._assert_tool_allowed(principal, operation, root_id=trusted_root_id)

        if self.policy_guard is None:
            raise BrokerAdapterError("POLICY_GUARD_MISSING", "Fail-closed: GnePolicyPort guard is required.")
        if not trusted_root_id:
            raise BrokerAdapterError("ROOT_GRANT_MISSING", "Fail-closed: explicit trusted_root_id grant is required.")
        self.policy_guard.authorize(principal, root_id=trusted_root_id, operation=operation, args=args)

        if not execute_now:
            idempotency_key = validate_idempotency_key(str(envelope.get("idempotency_key") or ""))
            correlation_id = str(envelope.get("correlation_id") or "")
            if not correlation_id or len(correlation_id) > 128:
                raise BrokerAdapterError("INVALID_CORRELATION_ID", "correlation_id must be 1..128 chars.")
            target_agent = str(envelope.get("target_agent") or ("gemini" if principal.agent_id == "chatgpt" else "chatgpt"))
            max_hops = int(envelope.get("max_hops", DEFAULT_MAX_HOPS))
            task = self.core.create_peer_task(
                principal,
                target_agent=target_agent,
                idempotency_key=idempotency_key,
                payload={"operation": operation, "arguments": dict(args)},
                correlation_id=correlation_id,
                parent_task=envelope.get("parent_task"),
                max_hops=max_hops,
            )
            return GwJobReceipt(
                task_id=task["task_id"],
                correlation_id=task["correlation_id"],
                status="queued",
                hop_count=task.get("hop_count", 0),
                max_hops=task.get("max_hops", max_hops),
            ).to_dict()

        if not task_id or not lease_id:
            raise BrokerAdapterError("MISSING_TASK_OR_LEASE", "execute_now=True requires explicit task_id and lease_id.")
        task = self.core.broker.get_task(task_id)
        task_context = task.get("context")
        if task_context is None and isinstance(task.get("context_json"), str):
            try:
                task_context = json.loads(task["context_json"])
            except Exception:
                task_context = None
        if "target_agent" in task and "instructions" in task:
            if task_context is None:
                task_context = {"payload": task.get("payload")} if "payload" in task else {}
            expected_sha = compute_request_sha256({
                "target_agent": task.get("target_agent"),
                "instructions": task.get("instructions"),
                "context": task_context,
                "parent_task_id": task.get("parent_task_id"),
                "max_hops": task.get("max_hops"),
                "artifacts": task.get("artifacts", []),
            })
        else:
            expected_sha = compute_request_sha256({"operation": operation, "arguments": dict(args)})
        if task.get("request_sha256") != expected_sha:
            raise BrokerAdapterError("PAYLOAD_MISMATCH", "execute_now payload does not match task.request_sha256.")
        task_payload = task.get("payload")
        if isinstance(task_payload, dict):
            if task_payload.get("operation") != operation or task_payload.get("arguments") != dict(args):
                raise BrokerAdapterError("PAYLOAD_MISMATCH", "execute_now payload does not match task.payload.")

        # Pre-execution lease/state checks happen inside execute_with_lease before start_running;
        # only transition to failed if execution or spill itself fails after lease confirmation.
        exec_started = False
        checkpoint_saved = False
        try:
            exec_out = self.core.execute_with_lease(
                principal,
                task_id=task_id,
                lease_id=lease_id,
                tool_name=operation,
                args=args,
                submit=False,
                trusted_root_id=trusted_root_id,
            )
            exec_started = True
            result_env = exec_out["tool_result"]
            if isinstance(result_env, Mapping) and result_env.get("ok") is False:
                raise BrokerAdapterError(
                    str(result_env.get("error") or "GNE_EXECUTION_FAILED"),
                    str(result_env.get("detail") or "GNE tool returned ok=False."),
                )
            if principal.role == "peer" and operation in ("gne_fs_list", "gne_fs_stat", "gne_fs_read", "gne_fs_read_multi"):
                grant_root = _validate_root_no_reparse(str(self.policy_guard.allowed_roots[trusted_root_id]["path"]))  # type: ignore[attr-defined]
                result_env = _sanitize_peer_fs_output(result_env, grant_root)
            artifacts = list(exec_out["artifacts"])
            if result_env is not None:
                raw_bytes = canonical_json(result_env).encode("utf-8")
                if len(raw_bytes) > MAX_INLINE_RESULT_BYTES:
                    if self.spill_port is None:
                        raise BrokerAdapterError("SPILL_PORT_MISSING", "Result >32 KiB requires ArtifactSpillPort.")
                    try:
                        spilled: ArtifactRef = self.spill_port.spill(task_id, raw_bytes)
                    except Exception as spill_exc:
                        raise BrokerAdapterError("SPILL_FAILED", f"Artifact spill failed: {spill_exc}") from spill_exc
                    if spilled.sha256 != hashlib.sha256(raw_bytes).hexdigest():
                        raise BrokerAdapterError("SPILL_HASH_MISMATCH", "Spilled artifact SHA-256 mismatch.")
                    artifacts.append(normalize_artifact_ref_to_schema(spilled.to_dict()))
                    result_env = None
            res_idem = validate_idempotency_key(f"res-{task_id[:16]}")
            done = self.core.broker.submit_result(
                principal,
                task_id,
                {
                    "lease_id": lease_id,
                    "result_idempotency_key": res_idem,
                    "summary": f"Completed {operation}",
                    "result": result_env,
                    "artifacts": artifacts,
                },
            )
            return GwJobReceipt(
                task_id=done["task_id"],
                correlation_id=done["correlation_id"],
                status=done["state"] if done["state"] in GW_JOB_STATES else "completed",
                hop_count=done.get("hop_count", 0),
                max_hops=done.get("max_hops", DEFAULT_MAX_HOPS),
                result_envelope=done.get("result_envelope"),
                artifacts=artifacts,
            ).to_dict()
        except BrokerAdapterError as exc:
            if not exec_started:
                raise
            if checkpoint_saved:
                # The exact result is durably checkpointed. The caller owns safe
                # resubmission; never convert a transient broker error into task failure.
                raise
            err_env = _map_error_envelope(exc)
            self.core.broker.fail_task(principal, task_id, err_env, lease_id=lease_id)
            return GwJobReceipt(
                task_id=task_id,
                correlation_id=task.get("correlation_id", ""),
                status="failed",
                hop_count=task.get("hop_count", 0),
                max_hops=task.get("max_hops", DEFAULT_MAX_HOPS),
                error_envelope=err_env,
            ).to_dict()
    def execute_broker_task(
        self,
        principal: TrustedPrincipal,
        *,
        task_id: str,
        lease_id: str,
        trusted_root_id: str,
        execution_principal: TrustedPrincipal,
        result_checkpoint: Callable[[Mapping[str, Any]], None],
        extend_ms: int = 300_000,
        submit: bool = True,
    ) -> dict[str, Any]:
        """Execute one already-claimed Worker task through locally guarded GNE.

        principal authenticates the D1 broker lease (the ChatGPT peer).
        execution_principal is the trusted local Windows owner identity used
        only for GNE authorization and request context. The result checkpoint is
        mandatory so the caller can durably persist the exact result before D1
        submission; an uncertain execution must never be replayed.
        """
        _validate_principal(principal)
        _validate_principal(execution_principal)
        if principal.role != "peer" or principal.agent_id != "chatgpt":
            raise BrokerAdapterError("BROKER_PRINCIPAL_INVALID", "Worker GNE bridge requires the authenticated ChatGPT peer principal.")
        if execution_principal.role != "owner" or execution_principal.agent_id != principal.agent_id:
            raise BrokerAdapterError(
                "LOCAL_EXECUTION_PRINCIPAL_INVALID",
                "A local owner principal for the same ChatGPT agent is required.",
            )
        if not callable(result_checkpoint):
            raise BrokerAdapterError("RESULT_CHECKPOINT_REQUIRED", "A durable result checkpoint is required before broker submission.")
        if type(extend_ms) is not int or not 1_000 <= extend_ms <= 900_000:
            raise BrokerAdapterError("INVALID_LEASE_EXTENSION", "extend_ms must be between 1000 and 900000.")
        if not task_id or not lease_id:
            raise BrokerAdapterError("MISSING_TASK_OR_LEASE", "task_id and lease_id are required.")

        task = self.core.broker.get_task(task_id)
        if task.get("target_agent") != principal.agent_id:
            raise BrokerAdapterError("TASK_TARGET_MISMATCH", "Broker task is not targeted to the authenticated ChatGPT peer.")
        if task.get("state") != "claimed":
            raise BrokerAdapterError("INVALID_TASK_STATE", f"Worker task must be claimed before local execution, got {task.get('state')!r}.")
        lease = task.get("lease")
        if not isinstance(lease, Mapping) or lease.get("lease_id") != lease_id:
            raise BrokerAdapterError("LEASE_MISMATCH", "Worker lease token does not match the claimed task.")
        if lease.get("owner_agent") != principal.agent_id:
            raise BrokerAdapterError("LEASE_OWNER_MISMATCH", "Worker lease is not owned by the ChatGPT peer.")
        lease_principal = lease.get("owner_principal_id") or lease.get("owner_principal")
        if lease_principal and lease_principal != principal.principal_id:
            raise BrokerAdapterError("LEASE_PRINCIPAL_MISMATCH", "Worker lease principal does not match the authenticated bridge principal.")

        payload = task.get("payload")
        if not isinstance(payload, Mapping):
            raise BrokerAdapterError("INVALID_TASK_PAYLOAD", "Worker task payload must be an object.")
        _reject_forged_identity_fields(payload, "Worker task payload")
        if set(payload.keys()) != {"operation", "arguments"}:
            raise BrokerAdapterError("INVALID_TASK_PAYLOAD", "Worker task payload must contain exactly operation and arguments.")
        operation = payload.get("operation")
        args = payload.get("arguments")
        if not isinstance(operation, str) or not operation or not isinstance(args, Mapping):
            raise BrokerAdapterError("INVALID_TASK_PAYLOAD", "Worker task operation must be a string and arguments must be an object.")
        _reject_forged_identity_fields(args, "Worker task arguments")
        self._assert_tool_allowed(
            principal,
            operation,
            root_id=trusted_root_id,
            requester_principal_id=task.get("requester_principal_id"),
        )

        if self.policy_guard is None:
            raise BrokerAdapterError("POLICY_GUARD_MISSING", "Fail-closed: local GNE policy guard is required.")
        if not trusted_root_id:
            raise BrokerAdapterError("ROOT_GRANT_MISSING", "Fail-closed: explicit local root grant is required.")
        self.policy_guard.authorize(
            execution_principal,
            root_id=trusted_root_id,
            operation=operation,
            args=args,
        )

        exec_started = False
        try:
            exec_out = self.core.execute_with_lease(
                principal,
                task_id=task_id,
                lease_id=lease_id,
                tool_name=operation,
                args=args,
                extend_ms=extend_ms,
                submit=False,
                trusted_root_id=trusted_root_id,
                execution_principal=execution_principal,
            )
            exec_started = True
            result_env = exec_out["tool_result"]
            if isinstance(result_env, Mapping) and result_env.get("ok") is False:
                raise BrokerAdapterError(
                    str(result_env.get("error") or "GNE_EXECUTION_FAILED"),
                    str(result_env.get("detail") or "GNE tool returned ok=False."),
                )
            if principal.role == "peer" and operation in ("gne_fs_list", "gne_fs_stat", "gne_fs_read", "gne_fs_read_multi"):
                grant = getattr(self.policy_guard, "allowed_roots", {}).get(trusted_root_id)
                if not isinstance(grant, Mapping) or not grant.get("path"):
                    raise BrokerAdapterError("ROOT_GRANT_DENIED", "Local root grant path is unavailable for output sanitization.")
                grant_root = _validate_root_no_reparse(str(grant["path"]))
                result_env = _sanitize_peer_fs_output(result_env, grant_root)

            artifacts = list(exec_out["artifacts"])
            if result_env is not None:
                raw_bytes = canonical_json(result_env).encode("utf-8")
                if len(raw_bytes) > MAX_INLINE_RESULT_BYTES:
                    if self.spill_port is None:
                        raise BrokerAdapterError("SPILL_PORT_MISSING", "Result >32 KiB requires ArtifactSpillPort.")
                    try:
                        spilled: ArtifactRef = self.spill_port.spill(task_id, raw_bytes)
                    except Exception as spill_exc:
                        raise BrokerAdapterError("SPILL_FAILED", f"Artifact spill failed: {spill_exc}") from spill_exc
                    if spilled.sha256 != hashlib.sha256(raw_bytes).hexdigest():
                        raise BrokerAdapterError("SPILL_HASH_MISMATCH", "Spilled artifact SHA-256 mismatch.")
                    artifacts.append(normalize_artifact_ref_to_schema(spilled.to_dict()))
                    result_env = None

            result_request = {
                "lease_id": lease_id,
                "result_idempotency_key": validate_idempotency_key(f"res-{task_id[:16]}"),
                "summary": f"Completed {operation}",
                "result": result_env,
                "artifacts": artifacts,
            }
            result_checkpoint(result_request)
            checkpoint_saved = True
            if not submit:
                return {
                    "task_id": task_id,
                    "correlation_id": task.get("correlation_id", ""),
                    "status": "result_ready",
                    "result_request": result_request,
                    "artifacts": artifacts,
                }
            done = self.core.broker.submit_result(principal, task_id, result_request)
            return GwJobReceipt(
                task_id=done["task_id"],
                correlation_id=done["correlation_id"],
                status=done["state"] if done["state"] in GW_JOB_STATES else "completed",
                hop_count=done.get("hop_count", 0),
                max_hops=done.get("max_hops", DEFAULT_MAX_HOPS),
                result_envelope=done.get("result_envelope"),
                artifacts=artifacts,
            ).to_dict()
        except BrokerAdapterError as exc:
            if not exec_started:
                raise
            err_env = _map_error_envelope(exc)
            self.core.broker.fail_task(principal, task_id, err_env, lease_id=lease_id)
            return GwJobReceipt(
                task_id=task_id,
                correlation_id=task.get("correlation_id", ""),
                status="failed",
                hop_count=task.get("hop_count", 0),
                max_hops=task.get("max_hops", DEFAULT_MAX_HOPS),
                error_envelope=err_env,
            ).to_dict()

