"""Focused tests for principal-bound CapabilityRegistry."""

from __future__ import annotations

import unittest

from broker_gne_adapter.capability_registry import (
    CANONICAL_GNE_TOOLS,
    CapabilityRegistry,
    PrincipalGrantBinding,
)
from broker_gne_adapter.contract import PEER_ALLOWED_GNE_TOOLS, TrustedPrincipal


class CapabilityRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.p1_id = "prin_" + ("1" * 32)
        self.p2_id = "prin_" + ("2" * 32)
        self.p3_id = "prin_" + ("3" * 32)
        self.unknown_id = "prin_" + ("9" * 32)
        self.user_grant = {"access": "rw", "terminal": True}
        self.registry = CapabilityRegistry(
            principal_bindings={
                self.p1_id: PrincipalGrantBinding("chatgpt1", {"user": self.user_grant}),
                self.p2_id: PrincipalGrantBinding("chatgpt2", {"user": self.user_grant}),
                self.p3_id: PrincipalGrantBinding("gemini", {"user": self.user_grant}),
            }
        )
        self.owner = TrustedPrincipal(principal_id="owner-1", role="owner", agent_id="owner")
        self.p1 = TrustedPrincipal(principal_id=self.p1_id, role="peer", agent_id="chatgpt")
        self.p2 = TrustedPrincipal(principal_id=self.p2_id, role="peer", agent_id="chatgpt")
        self.p3 = TrustedPrincipal(principal_id=self.p3_id, role="peer", agent_id="gemini")
        self.unknown = TrustedPrincipal(principal_id=self.unknown_id, role="peer", agent_id="chatgpt")
        self.missing = TrustedPrincipal(principal_id="", role="peer", agent_id="chatgpt")

    def test_canonical_25_tools_loaded(self) -> None:
        self.assertEqual(len(CANONICAL_GNE_TOOLS), 25)

    def test_mapped_principals_get_rw_and_terminal_on_bound_user_root(self) -> None:
        for principal in (self.p1, self.p2, self.p3):
            self.assertTrue(self.registry.is_operation_allowed(principal, "gne_fs_write", root_id="user"))
            self.assertTrue(self.registry.is_operation_allowed(principal, "gne_term_start", root_id="user"))

    def test_unknown_principal_denied_without_binding(self) -> None:
        for op in PEER_ALLOWED_GNE_TOOLS:
            self.assertFalse(self.registry.is_operation_allowed(self.unknown, op, root_id="user"))
        self.assertFalse(self.registry.is_operation_allowed(self.unknown, "gne_fs_write", root_id="user"))
        self.assertFalse(self.registry.is_operation_allowed(self.unknown, "gne_term_start", root_id="user"))

    def test_empty_principal_bindings_denies_all_remote_peer_capabilities(self) -> None:
        empty_registry = CapabilityRegistry()
        for op in ("gne_fs_read", "gne_fs_list", "gne_fs_stat", "gne_fs_write", "gne_process_list"):
            self.assertFalse(empty_registry.is_operation_allowed(self.p1, op, root_id="user"))

    def test_process_tools_require_explicit_terminal_grant(self) -> None:
        self.assertFalse(
            self.registry.is_operation_allowed(
                self.p1,
                "gne_process_kill",
                root_id="user",
                root_grant={"access": "rw", "terminal": False},
            )
        )
        self.assertTrue(
            self.registry.is_operation_allowed(
                self.p1,
                "gne_process_kill",
                root_id="user",
                root_grant={"access": "rw", "terminal": True},
            )
        )

    def test_terminal_and_search_followups_remain_denied_to_non_gemini_peers(self) -> None:
        followup_tools = (
            "gne_term_read",
            "gne_term_list",
            "gne_term_interact",
            "gne_term_terminate",
            "gne_search_read",
            "gne_search_stop",
        )
        for principal in (self.p1, self.p2):
            for op in followup_tools:
                self.assertFalse(
                    self.registry.is_operation_allowed(
                        principal,
                        op,
                        root_id="user",
                        root_grant={"access": "rw", "terminal": True},
                    )
                )

    def test_gemini_profile_gets_all_25_gne_tools_on_bound_rw_terminal_root(self) -> None:
        for op in CANONICAL_GNE_TOOLS:
            with self.subTest(operation=op):
                self.assertTrue(
                    self.registry.is_operation_allowed(
                        self.p1,
                        op,
                        root_id="user",
                        root_grant={"access": "rw", "terminal": True},
                        requester_principal_id=self.p3_id,
                    )
                )

    def test_principal_cannot_use_unbound_root_grant(self) -> None:
        self.assertFalse(
            self.registry.is_operation_allowed(
                self.p1,
                "gne_fs_write",
                root_id="other_root",
                root_grant={"access": "rw", "terminal": True},
            )
        )

    def test_missing_principal_denied(self) -> None:
        self.assertFalse(self.registry.is_operation_allowed(self.missing, "gne_fs_read", root_id="user"))
        self.assertFalse(self.registry.is_operation_allowed(self.missing, "gne_fs_write", root_id="user"))

    def test_owner_preserved(self) -> None:
        for op in CANONICAL_GNE_TOOLS:
            self.assertTrue(self.registry.is_operation_allowed(self.owner, op))


if __name__ == "__main__":
    unittest.main()
