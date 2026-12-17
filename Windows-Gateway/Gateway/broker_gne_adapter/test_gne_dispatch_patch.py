from __future__ import annotations

from pathlib import Path
import sys
import unittest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(_GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_DIR))

import gne.fs as gne_fs  # noqa: E402


class GneDispatchPatchTests(unittest.TestCase):
    def test_dispatch_strips_forged_run_id_and_preserves_trusted_context(self) -> None:
        from gne import dispatch

        captured: dict[str, object] = {}

        def _fake_write(path: str, content: str, **kwargs: object) -> dict[str, object]:
            captured.clear()
            captured.update({"path": path, "content": content, **kwargs})
            return {"ok": True}

        orig_write = gne_fs.write_file
        gne_fs.write_file = _fake_write
        try:
            # Exercise the actual integrated dispatch module, not a patched temporary copy.
            dispatch.invoke("gne_fs_write", {
                "path": "a.txt",
                "content": "hi",
                "actor": "forged_actor",
                "owner_agent": "forged_agent",
                "run_id": "forged_run",
                "task_id": "forged_task",
            })
            for key in ("actor", "owner_agent", "run_id", "task_id"):
                self.assertNotIn(key, captured)

            with dispatch.request_context(
                actor="trusted_actor",
                owner_agent="gemini",
                run_id="trusted_run",
                task_id="trusted_task",
            ):
                dispatch.invoke("gne_fs_write", {
                    "path": "a.txt",
                    "content": "hi",
                    "actor": "forged_actor",
                    "owner_agent": "forged_agent",
                    "run_id": "forged_run",
                    "task_id": "forged_task",
                })
            self.assertEqual(captured["actor"], "trusted_actor")
            self.assertEqual(captured["run_id"], "trusted_run")
        finally:
            gne_fs.write_file = orig_write


if __name__ == "__main__":
    unittest.main()
