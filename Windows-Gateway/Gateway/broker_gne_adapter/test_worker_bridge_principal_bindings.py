"""Focused test for BrokerTaskRunner principal_bindings forwarding."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from broker_gne_adapter.worker_bridge import BrokerTaskRunner, CallbackPendingStore


class BrokerTaskRunnerPrincipalBindingsTests(unittest.TestCase):
    def test_real_runner_forwards_principal_bindings_to_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root_dir = Path(td) / "ws"
            root_dir.mkdir()
            roots_file = Path(td) / "roots.json"
            roots_file.write_text(
                json.dumps({"user": {"path": str(root_dir), "access": "rw", "terminal": True, "only": []}}),
                encoding="utf-8",
            )
            bindings = {
                "prin_" + ("1" * 32): {"profile_id": "chatgpt1", "allowed_roots": {"user": {"access": "rw", "terminal": True}}},
                "prin_" + ("2" * 32): {"profile_id": "chatgpt2", "allowed_roots": {"user": {"access": "rw", "terminal": True}}},
                "prin_" + ("3" * 32): {"profile_id": "gemini", "allowed_roots": {"user": {"access": "rw", "terminal": True}}},
            }
            runner = BrokerTaskRunner(
                {"origin": "https://example.invalid", "key": "a" * 64},
                lambda cfg, payload: {"ok": True},
                CallbackPendingStore(lambda: None, lambda v: None, lambda: None),
                roots_path=roots_file,
                principal_bindings=bindings,
            )
            self.assertEqual(set(runner.adapter.capability_registry.principal_bindings.keys()), set(bindings.keys()))

            runner_empty = BrokerTaskRunner(
                {"origin": "https://example.invalid", "key": "a" * 64},
                lambda cfg, payload: {"ok": True},
                CallbackPendingStore(lambda: None, lambda v: None, lambda: None),
                roots_path=roots_file,
            )
            self.assertEqual(runner_empty.adapter.capability_registry.principal_bindings, {})


if __name__ == "__main__":
    unittest.main()
