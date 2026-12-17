"""Centralized capability policy and registry for GNE operations."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Mapping

from gne.fastmcp_adapter import TOOL_SPECS

from .contract import PEER_ALLOWED_GNE_TOOLS, TrustedPrincipal

if len(TOOL_SPECS) != 19:
    raise RuntimeError(f"Expected 19 canonical GNE tools in TOOL_SPECS, found {len(TOOL_SPECS)}")

CANONICAL_GNE_TOOLS: frozenset[str] = frozenset(TOOL_SPECS.keys())


def _required_grant_for_tool(tool_name: str) -> str:
    if tool_name in PEER_ALLOWED_GNE_TOOLS:
        return "read"
    if tool_name.startswith(("gne_term_", "gne_proc_", "gne_process_")):
        return "terminal"
    return "write"


@dataclass(frozen=True)
class PrincipalProfile:
    """Explicit least-privilege capability profile for an authenticated principal."""

    profile_id: str
    default_allowed: frozenset[str]
    allow_write_with_rw_grant: bool = False
    allow_terminal_with_grant: bool = False


@dataclass(frozen=True)
class PrincipalGrantBinding:
    """Principal-bound root grants for an exact authenticated principal_id."""

    profile_id: str
    allowed_roots: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


DEFAULT_PROFILES: dict[str, PrincipalProfile] = {
    "owner": PrincipalProfile(
        profile_id="owner",
        default_allowed=CANONICAL_GNE_TOOLS,
        allow_write_with_rw_grant=True,
        allow_terminal_with_grant=True,
    ),
    "chatgpt1": PrincipalProfile(
        profile_id="chatgpt1",
        default_allowed=PEER_ALLOWED_GNE_TOOLS,
        allow_write_with_rw_grant=True,
        allow_terminal_with_grant=True,
    ),
    "chatgpt2": PrincipalProfile(
        profile_id="chatgpt2",
        default_allowed=PEER_ALLOWED_GNE_TOOLS,
        allow_write_with_rw_grant=True,
        allow_terminal_with_grant=True,
    ),
    "gemini": PrincipalProfile(
        profile_id="gemini",
        default_allowed=PEER_ALLOWED_GNE_TOOLS,
        allow_write_with_rw_grant=True,
        allow_terminal_with_grant=True,
    ),
    "peer": PrincipalProfile(
        profile_id="peer",
        default_allowed=PEER_ALLOWED_GNE_TOOLS,
        allow_write_with_rw_grant=False,
        allow_terminal_with_grant=False,
    ),
}


_PRIN_RE = re.compile(r"^prin_[0-9a-f]{32}$")
_PEER_PROFILE_IDS = frozenset({"chatgpt1", "chatgpt2", "gemini"})


def parse_principal_bindings(raw: Mapping[str, Any] | None) -> dict[str, PrincipalGrantBinding]:
    """Strictly parse DPAPI/config principal_bindings into PrincipalGrantBinding objects."""
    if not raw:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("principal_bindings must be a mapping")
    parsed: dict[str, PrincipalGrantBinding] = {}
    for pid, spec in raw.items():
        if not isinstance(pid, str) or not _PRIN_RE.fullmatch(pid):
            raise ValueError(f"Invalid principal_id key: {pid!r}")
        if isinstance(spec, PrincipalGrantBinding):
            if spec.profile_id not in _PEER_PROFILE_IDS:
                raise ValueError(f"Invalid profile_id: {spec.profile_id!r}")
            roots = spec.allowed_roots
            if not isinstance(roots, Mapping) or not roots:
                raise ValueError(f"allowed_roots must be a non-empty mapping for {pid!r}")
            for rname, rgrant in roots.items():
                if not isinstance(rname, str) or not rname or not isinstance(rgrant, Mapping):
                    raise ValueError(f"Invalid root grant for {pid!r}: {rname!r}")
                if rgrant.get("access") not in ("r", "ro", "rw") or not isinstance(rgrant.get("terminal"), bool):
                    raise ValueError(f"Invalid access/terminal for {pid!r} root {rname!r}")
            parsed[pid] = spec
            continue
        if not isinstance(spec, Mapping):
            raise ValueError(f"Invalid binding spec for {pid!r}")
        prof_id = spec.get("profile_id")
        if prof_id not in _PEER_PROFILE_IDS:
            raise ValueError(f"Invalid profile_id: {prof_id!r}")
        roots = spec.get("allowed_roots")
        if not isinstance(roots, Mapping) or not roots:
            raise ValueError(f"allowed_roots must be a non-empty mapping for {pid!r}")
        for rname, rgrant in roots.items():
            if not isinstance(rname, str) or not rname or not isinstance(rgrant, Mapping):
                raise ValueError(f"Invalid root grant for {pid!r}: {rname!r}")
            if rgrant.get("access") not in ("r", "ro", "rw") or not isinstance(rgrant.get("terminal"), bool):
                raise ValueError(f"Invalid access/terminal for {pid!r} root {rname!r}")
        parsed[pid] = PrincipalGrantBinding(profile_id=prof_id, allowed_roots=dict(roots))
    return parsed


class CapabilityRegistry:
    """Centralized capability policy/registry for all 19 canonical GNE tools."""

    def __init__(
        self,
        profiles: Mapping[str, PrincipalProfile] | None = None,
        principal_map: Mapping[str, str] | None = None,
        principal_bindings: Mapping[str, PrincipalGrantBinding] | None = None,
    ) -> None:
        self.profiles = dict(profiles or DEFAULT_PROFILES)
        self.principal_map = dict(principal_map or {})
        self.principal_bindings = dict(principal_bindings or {})

    def resolve_profile(
        self,
        principal: TrustedPrincipal,
        *,
        requester_principal_id: str | None = None,
    ) -> PrincipalProfile:
        if principal.role == "owner":
            return self.profiles["owner"]
        pid = requester_principal_id or principal.principal_id
        if not pid:
            return self.profiles["peer"]
        if pid in self.principal_bindings:
            prof_id = self.principal_bindings[pid].profile_id
            if prof_id in self.profiles:
                return self.profiles[prof_id]
        mapped = self.principal_map.get(pid)
        if mapped and mapped in self.profiles:
            return self.profiles[mapped]
        return self.profiles["peer"]

    def is_operation_allowed(
        self,
        principal: TrustedPrincipal,
        operation: str,
        *,
        root_id: str | None = None,
        root_grant: Mapping[str, Any] | None = None,
        requester_principal_id: str | None = None,
    ) -> bool:
        if operation not in CANONICAL_GNE_TOOLS:
            return False
        if principal.role == "owner":
            return True
        pid = requester_principal_id or principal.principal_id
        if not pid:
            return False
        profile = self.resolve_profile(principal, requester_principal_id=requester_principal_id)
        if operation in (
            "gne_term_read",
            "gne_term_list",
            "gne_term_interact",
            "gne_term_terminate",
            "gne_search_read",
            "gne_search_stop",
        ) and profile.profile_id != "gemini":
            return False
        binding = self.principal_bindings.get(pid)
        if binding is None or not root_id:
            return False
        bound_root = binding.allowed_roots.get(root_id)
        if bound_root is None:
            return False
        effective_grant = bound_root if root_grant is None else root_grant
        req = _required_grant_for_tool(operation)
        if req == "read":
            return (
                bound_root.get("access") in ("r", "ro", "rw")
                and effective_grant.get("access") in ("r", "ro", "rw")
            )
        if req == "write":
            return (
                profile.allow_write_with_rw_grant
                and bound_root.get("access") == "rw"
                and effective_grant.get("access") == "rw"
            )
        if req == "terminal":
            return (
                profile.allow_terminal_with_grant
                and bool(bound_root.get("terminal"))
                and bool(effective_grant.get("terminal"))
            )
        return False
