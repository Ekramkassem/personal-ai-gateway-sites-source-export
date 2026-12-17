"""Unit tests for Gateway/gne/ledger.py."""

from __future__ import annotations

from contextlib import closing
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

GATEWAY_DIR = str(Path(__file__).resolve().parent.parent)
if GATEWAY_DIR not in sys.path:
    sys.path.insert(0, GATEWAY_DIR)

from gne import fs, ledger  # noqa: E402


class TestLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "ledger.sqlite3"
        self.ldg = ledger.Ledger(
            self.db_path,
            max_undo_entries=5,
            max_blob_total_bytes=4096,
            max_age_seconds=3600.0,
            max_audit_entries=10,
        )

    def test_wal_mode_and_content_addressed_dedup(self) -> None:
        p1 = self.root / "f1.txt"
        p2 = self.root / "f2.txt"
        res1 = fs.write_file(p1, "shared payload\n", ledger=self.ldg, run_id="r1")
        res2 = fs.write_file(p2, "shared payload\n", ledger=self.ldg, run_id="r2")
        self.assertTrue(res1["ok"] and res2["ok"])

        st = self.ldg.stats()
        self.assertEqual(st["journal_mode"].lower(), "wal")
        self.assertEqual(st["undo_entries"], 2)
        # Identical payload written twice -> deduplicated to 1 content-addressed blob
        self.assertEqual(st["blob_count"], 1)

    def test_undo_write_create_overwrite_and_conflict(self) -> None:
        p = self.root / "doc.txt"
        # Undo newly created file -> removes file
        w_new = fs.write_file(p, "initial\n", ledger=self.ldg)
        self.assertTrue(p.exists())
        u1 = self.ldg.undo(w_new["undo_id"])
        self.assertTrue(u1["ok"] and u1["undone"])
        self.assertFalse(p.exists())

        # Double undo rejected
        u1_again = self.ldg.undo(w_new["undo_id"])
        self.assertFalse(u1_again["ok"])
        self.assertEqual(u1_again["error"], "already_undone")

        # Overwrite with BOM + CRLF -> undo restores exact original bytes
        p.write_bytes(b"\xef\xbb\xbfhello\r\nworld\r\n")
        w_mod = fs.write_file(p, "changed\n", ledger=self.ldg)
        self.assertEqual(p.read_bytes(), b"\xef\xbb\xbfchanged\r\n")

        # External modification causes conflict unless force=True
        p.write_bytes(b"external-edit")
        conflict = self.ldg.undo(w_mod["undo_id"])
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error"], "post_edit_conflict")

        forced = self.ldg.undo(w_mod["undo_id"], force=True)
        self.assertTrue(forced["ok"])
        self.assertEqual(p.read_bytes(), b"\xef\xbb\xbfhello\r\nworld\r\n")

    def test_undo_move(self) -> None:
        src = self.root / "a.txt"
        dst = self.root / "b.txt"
        src.write_text("move-me", encoding="utf-8")
        mv = fs.move_file(src, dst, ledger=self.ldg, run_id="mv")
        self.assertTrue(mv["ok"])
        self.assertTrue(dst.exists() and not src.exists())

        u = self.ldg.undo(mv["undo_id"])
        self.assertTrue(u["ok"])
        self.assertTrue(src.exists() and not dst.exists())
        self.assertEqual(src.read_text(encoding="utf-8"), "move-me")

    def test_ring_retention_and_blob_gc(self) -> None:
        p = self.root / "ring.txt"
        undo_ids: list[str] = []
        for i in range(8):
            res = fs.write_file(p, f"version-{i}\n", ledger=self.ldg)
            undo_ids.append(res["undo_id"])

        st = self.ldg.stats()
        self.assertLessEqual(st["undo_entries"], 5)
        self.assertLessEqual(st["audit_entries"], 10)
        # Oldest entry evicted
        old_undo = self.ldg.undo(undo_ids[0])
        self.assertFalse(old_undo["ok"])
        self.assertEqual(old_undo["error"], "undo_entry_not_found")

        # Age retention via backdated timestamp
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE undo_ring SET created_at = ?", (time.time() - 7200,))
            conn.execute("UPDATE audit_log SET ts = ?", (time.time() - 7200,))
            conn.commit()
        pruned = self.ldg.prune()
        self.assertGreaterEqual(pruned["removed_undo"], 1)
        self.assertGreaterEqual(pruned["removed_blobs"], 1)

    def test_redacted_audit_never_stores_secrets_or_code(self) -> None:
        # Synthetic, deliberately invalid values used only to verify secret redaction.
        secret_tok = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
        gh_tok = "ghp_1234567890abcdef1234567890abcdef"
        url_secret = "https://alice:supersecretpass@example.com/db"
        self.ldg.record_audit(
            action="test",
            target=url_secret,
            detail={
                "api_key": "my-raw-key",
                "authorization": f"Bearer {secret_tok}",
                "content": "def secret_code(): return 42",
                "old_string": "foo",
                "note": f"leaked {gh_tok} and {url_secret}",
            },
        )
        rows = self.ldg.query_audit(limit=5)
        self.assertEqual(len(rows), 1)
        detail = rows[0]["detail"]
        self.assertEqual(detail["api_key"], "[REDACTED]")
        self.assertEqual(detail["authorization"], "[REDACTED]")
        self.assertTrue(detail["content"]["redacted"])
        self.assertTrue(detail["old_string"]["redacted"])
        self.assertNotIn(secret_tok, str(rows))
        self.assertNotIn(gh_tok, str(rows))
        self.assertNotIn("supersecretpass", str(rows))
        self.assertNotIn("secret_code", str(rows))

        # Check raw SQLite bytes as well
        raw_db = self.db_path.read_bytes()
        for forbidden in (b"supersecretpass", b"my-raw-key", gh_tok.encode(), secret_tok.encode(), b"secret_code"):
            self.assertNotIn(forbidden, raw_db)

    def test_two_phase_reconcile_pending_after_crash(self) -> None:
        p = self.root / "crash.txt"
        before = b"before-crash\n"
        after = b"after-crash\n"
        p.write_bytes(before)

        uid = self.ldg.prepare_mutation(
            op="edit",
            path=str(p),
            before_bytes=before,
            after_bytes=after,
        )
        # Simulate atomic replace completing right before process crash (before finalize_mutation)
        p.write_bytes(after)
        self.assertEqual(self.ldg.stats()["pending_undo_entries"], 1)

        rec = self.ldg.reconcile_pending()
        self.assertEqual(rec["reconciled"], 1)
        self.assertEqual(rec["committed"], 1)

        # Now undo works seamlessly!
        u = self.ldg.undo(uid)
        self.assertTrue(u["ok"] and u["undone"])
        self.assertEqual(p.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
