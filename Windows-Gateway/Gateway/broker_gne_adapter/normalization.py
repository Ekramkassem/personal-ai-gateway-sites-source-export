from __future__ import annotations

"""Explicit, lossless normalization between Stage 2 JSON Schema and JS Reference Broker."""

from typing import Any, Mapping

from .contract import ALLOWED_TRANSITIONS, BrokerAdapterError, HARD_MAX_HOPS, TrustedPrincipal

SCHEMA_MAX_HOPS = 16


def to_js_runtime_task(schema_task: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a Stage 2 JSON-Schema task record into JS reference runtime shape.

    Never silently clamps max_hops > HARD_MAX_HOPS (8); raises MAX_HOPS_DRIFT instead.
    """
    max_hops = int(schema_task["max_hops"])
    if max_hops < 1 or max_hops > HARD_MAX_HOPS:
        raise BrokerAdapterError(
            "MAX_HOPS_DRIFT",
            f"max_hops={max_hops} exceeds JS runtime HARD_MAX_HOPS={HARD_MAX_HOPS}.",
            {"max_hops": max_hops, "hard_max_hops": HARD_MAX_HOPS},
        )

    principal = schema_task["authenticated_principal"]
    if isinstance(principal, Mapping):
        principal_str = str(principal["principal_id"])
    else:
        principal_str = str(principal)

    heartbeat = schema_task.get("heartbeat") or {}
    last_hb = heartbeat.get("last_heartbeat_at")

    lease_in = schema_task.get("lease")
    lease_out: dict[str, Any] | None = None
    if lease_in is not None:
        lease_out = {
            "lease_id": lease_in["lease_token"],
            "owner_agent": lease_in["owner_agent"],
            "owner_principal": lease_in["owner_principal_id"],
            "acquired_at": lease_in["acquired_at"],
            "expires_at": lease_in["expires_at"],
            "heartbeat_at": last_hb,
        }

    out = dict(schema_task)
    out["authenticated_principal"] = principal_str
    out["lease"] = lease_out
    out.pop("heartbeat", None)
    return out


def to_schema_task(
    js_task: Mapping[str, Any],
    *,
    principal: TrustedPrincipal | None = None,
    auth_method: str | None = None,
    heartbeat_count: int | None = None,
    timeout_ms: int | None = None,
) -> dict[str, Any]:
    """Normalize a JS reference runtime task into Stage 2 JSON-Schema shape.

    Requires explicit auth_method (or TrustedPrincipal) and heartbeat metadata
    rather than silently inventing defaults.
    """
    max_hops = int(js_task["max_hops"])
    if max_hops < 1 or max_hops > SCHEMA_MAX_HOPS:
        raise BrokerAdapterError(
            "INVALID_MAX_HOPS",
            f"max_hops={max_hops} must be between 1 and {SCHEMA_MAX_HOPS}.",
        )

    raw_principal = js_task["authenticated_principal"]
    if isinstance(raw_principal, Mapping):
        principal_obj = dict(raw_principal)
    else:
        if not auth_method:
            raise BrokerAdapterError(
                "MISSING_AUTH_METHOD",
                "Cannot convert JS string authenticated_principal to Schema object without explicit auth_method.",
            )
        principal_obj = {
            "principal_id": principal.principal_id if principal else str(raw_principal),
            "agent_id": principal.agent_id if principal else str(js_task["source_agent"]),
            "role": principal.role if principal else "peer",
            "auth_method": auth_method,
        }

    if heartbeat_count is None or timeout_ms is None:
        raise BrokerAdapterError(
            "MISSING_HEARTBEAT_METADATA",
            "Cannot construct Schema top-level heartbeat without explicit heartbeat_count and timeout_ms.",
        )

    lease_in = js_task.get("lease")
    last_hb = lease_in.get("heartbeat_at") if lease_in is not None else None
    lease_out: dict[str, Any] | None = None
    if lease_in is not None:
        lease_out = {
            "owner_agent": lease_in["owner_agent"],
            "owner_principal_id": lease_in["owner_principal"],
            "lease_token": lease_in["lease_id"],
            "acquired_at": lease_in["acquired_at"],
            "expires_at": lease_in["expires_at"],
        }

    out = dict(js_task)
    out["authenticated_principal"] = principal_obj
    out["lease"] = lease_out
    out["heartbeat"] = {
        "last_heartbeat_at": last_hb,
        "heartbeat_count": heartbeat_count,
        "timeout_ms": timeout_ms,
    }
    return out


def validate_state_transition(from_state: str, to_state: str) -> None:
    """Enforce ALLOWED_TRANSITIONS, including dispatch_uncertain no-replay."""
    allowed = ALLOWED_TRANSITIONS.get(from_state)
    if allowed is None:
        raise BrokerAdapterError("INVALID_STATE", f"Unknown task state: {from_state!r}.")
    if to_state not in allowed:
        raise BrokerAdapterError(
            "INVALID_TRANSITION",
            f"Transition {from_state!r} -> {to_state!r} is forbidden; allowed: {sorted(allowed)}.",
            {"from_state": from_state, "to_state": to_state},
        )


def normalize_artifact_ref_to_schema(art: Mapping[str, Any]) -> dict[str, Any]:
    """Convert JS/Python ArtifactRef (name, content_type) -> Schema artifactRef (path, media_type)."""
    path = art.get("path") or art.get("name")
    if not path:
        raise BrokerAdapterError("INVALID_ARTIFACT", "ArtifactRef requires path or name.")
    out: dict[str, Any] = {"path": str(path), "sha256": str(art["sha256"])}
    if "size_bytes" in art and art["size_bytes"] is not None:
        out["size_bytes"] = int(art["size_bytes"])
    media = art.get("media_type") or art.get("content_type")
    if media is not None:
        out["media_type"] = str(media)
    return out


def normalize_artifact_ref_to_js(art: Mapping[str, Any]) -> dict[str, Any]:
    """Convert Schema artifactRef (path, media_type) -> JS/Python ArtifactRef (name, content_type)."""
    name = art.get("name") or art.get("path")
    if not name:
        raise BrokerAdapterError("INVALID_ARTIFACT", "ArtifactRef requires path or name.")
    out: dict[str, Any] = {"name": str(name), "sha256": str(art["sha256"])}
    if "size_bytes" in art and art["size_bytes"] is not None:
        out["size_bytes"] = int(art["size_bytes"])
    ctype = art.get("content_type") or art.get("media_type")
    if ctype is not None:
        out["content_type"] = str(ctype)
    return out


def normalize_result_envelope_to_schema(
    js_res: Mapping[str, Any],
    *,
    principal: TrustedPrincipal | None = None,
    auth_method: str | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    """Convert JS result_envelope -> Schema resultEnvelope without silent guessing."""
    sub_by = js_res["submitted_by_principal"]
    if isinstance(sub_by, Mapping):
        sub_obj = dict(sub_by)
    else:
        if not auth_method:
            raise BrokerAdapterError("MISSING_AUTH_METHOD", "submitted_by_principal requires explicit auth_method.")
        sub_obj = {
            "principal_id": principal.principal_id if principal else str(sub_by),
            "agent_id": principal.agent_id if principal else "gemini",
            "role": principal.role if principal else "peer",
            "auth_method": auth_method,
        }
    eff_summary = js_res.get("summary") or summary
    if not eff_summary:
        raise BrokerAdapterError("MISSING_SUMMARY", "Schema resultEnvelope requires explicit summary.")
    return {
        "result_idempotency_key": js_res.get("result_idempotency_key") or js_res["idempotency_key"],
        "submitted_at": js_res["submitted_at"],
        "submitted_by_principal": sub_obj,
        "summary": str(eff_summary),
        "payload": js_res.get("payload"),
        "payload_sha256": js_res.get("payload_sha256") or js_res["result_sha256"],
        "artifacts": [normalize_artifact_ref_to_schema(a) for a in js_res.get("artifacts", [])],
    }


def normalize_result_envelope_to_js(schema_res: Mapping[str, Any]) -> dict[str, Any]:
    """Convert Schema resultEnvelope -> JS result_envelope."""
    sub_by = schema_res["submitted_by_principal"]
    sub_str = str(sub_by["principal_id"]) if isinstance(sub_by, Mapping) else str(sub_by)
    return {
        "idempotency_key": schema_res["result_idempotency_key"],
        "submitted_at": schema_res["submitted_at"],
        "submitted_by_principal": sub_str,
        "summary": schema_res["summary"],
        "payload": schema_res.get("payload"),
        "result_sha256": schema_res["payload_sha256"],
        "artifacts": [normalize_artifact_ref_to_js(a) for a in schema_res.get("artifacts", [])],
    }
