"""Unit tests for Gateway/gne/edit.py."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

GATEWAY_DIR = str(Path(__file__).resolve().parent.parent)
if GATEWAY_DIR not in sys.path:
    sys.path.insert(0, GATEWAY_DIR)

from gne import edit, ledger  # noqa: E402


class TestEdit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ldg = ledger.Ledger(self.root / "ledger.sqlite3")

    def test_exact_edit_preserves_bom_crlf_and_supports_undo(self) -> None:
        p = self.root / "sample.py"
        original_bytes = b"\xef\xbb\xbfdef greet():\r\n    return 'hi'\r\n\r\ndef bye():\r\n    return 'bye'\r\n"
        p.write_bytes(original_bytes)

        # Caller passes LF old_string/new_string against a CRLF + UTF-8 BOM file
        res = edit.edit_block(
            p,
            "def greet():\n    return 'hi'",
            "def greet(name):\n    return f'hi {name}'",
            expected_replacements=1,
            run_id="edit-1",
            ledger=self.ldg,
        )
        self.assertTrue(res["ok"] and res["applied"])
        self.assertEqual(res["bom"], "utf-8-bom")
        self.assertEqual(res["newline"], "crlf")
        self.assertTrue(res["undo_id"])
        self.assertEqual(
            p.read_bytes(),
            b"\xef\xbb\xbfdef greet(name):\r\n    return f'hi {name}'\r\n\r\ndef bye():\r\n    return 'bye'\r\n",
        )

        # Undo restores byte-for-byte original (including BOM & CRLF)
        undone = edit.undo_edit(res["undo_id"], ledger=self.ldg)
        self.assertTrue(undone["ok"] and undone["undone"])
        self.assertEqual(p.read_bytes(), original_bytes)

    def test_ambiguity_and_count_mismatch_reject_without_mutation(self) -> None:
        p = self.root / "dup.txt"
        original = "item = 1\nother = 2\nitem = 1\n"
        p.write_text(original, encoding="utf-8")

        ambig = edit.edit_block(p, "item = 1", "item = 99", expected_replacements=1, ledger=self.ldg)
        self.assertFalse(ambig["ok"])
        self.assertFalse(ambig["applied"])
        self.assertEqual(ambig["error"], "ambiguous_match")
        self.assertEqual(ambig["match_count"], 2)
        self.assertEqual(len(ambig["match_locations"]), 2)
        self.assertEqual(p.read_text(encoding="utf-8"), original)

        # Expected 3, found 2 -> reject
        mismatch = edit.edit_block(p, "item = 1", "item = 99", expected_replacements=3, ledger=self.ldg)
        self.assertFalse(mismatch["ok"])
        self.assertEqual(mismatch["error"], "replacement_count_mismatch")
        self.assertEqual(p.read_text(encoding="utf-8"), original)

        # Expected 2, found 2 -> succeeds
        ok = edit.edit_block(p, "item = 1", "item = 99", expected_replacements=2, ledger=self.ldg)
        self.assertTrue(ok["ok"] and ok["applied"])
        self.assertEqual(ok["replacements"], 2)
        self.assertEqual(p.read_text(encoding="utf-8"), "item = 99\nother = 2\nitem = 99\n")

    def test_fuzzy_match_diagnostic_only_never_auto_applies(self) -> None:
        p = self.root / "code.py"
        original = (
            "def compute(x, y):\n"
            "    total = x + y\n"
            "    return total * 2\n"
        )
        p.write_text(original, encoding="utf-8")

        # Slight whitespace/character mismatch -> MUST NOT mutate!
        res = edit.edit_block(
            p,
            "def compute(x, y):\n    total = x + y\n    return total * 3\n",
            "def compute(x, y):\n    return 0\n",
            ledger=self.ldg,
        )
        self.assertFalse(res["ok"])
        self.assertFalse(res["applied"])
        self.assertEqual(res["error"], "no_exact_match")
        self.assertEqual(p.read_text(encoding="utf-8"), original)

        diag = res["diagnostic"]
        self.assertTrue(diag["diagnostic_only"])
        self.assertTrue(diag["never_auto_applied"])
        self.assertTrue(diag["candidates"])
        top = diag["candidates"][0]
        self.assertGreater(top["similarity"], 0.7)
        self.assertEqual(top["line_start"], 1)
        self.assertIn("-    return total * 2", top["diff"])
        self.assertIn("+    return total * 3", top["diff"])

    def test_fast_line_windowed_diagnostic_on_large_file(self) -> None:
        p = self.root / "large.py"
        lines = [f"def helper_{i}(val):\n    return val + {i}\n" for i in range(10000)]
        target_block = (
            "def target_anchor_fn(alpha, beta):\n"
            "    combined = alpha * beta\n"
            "    return combined + 7\n"
        )
        lines.insert(5000, target_block)
        p.write_text("".join(lines), encoding="utf-8")

        t0 = time.monotonic()
        res = edit.edit_block(
            p,
            "def target_anchor_fn(alpha, beta):\n    combined = alpha * beta\n    return combined + 999\n",
            "replacement",
            ledger=self.ldg,
        )
        elapsed = time.monotonic() - t0
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "no_exact_match")
        self.assertLess(elapsed, 1.5)
        cands = res["diagnostic"]["candidates"]
        self.assertTrue(cands)
        self.assertGreaterEqual(cands[0]["line_start"], 9990)
        self.assertLessEqual(cands[0]["line_start"], 10010)

    def test_dry_run_and_expected_sha256(self) -> None:
        p = self.root / "dry.txt"
        p.write_text("abc", encoding="utf-8")
        dry = edit.edit_block(p, "abc", "xyz", dry_run=True, ledger=self.ldg)
        self.assertTrue(dry["ok"] and dry["dry_run"] and not dry["applied"])
        self.assertEqual(p.read_text(encoding="utf-8"), "abc")

        bad = edit.edit_block(p, "abc", "xyz", expected_sha256="0" * 64, ledger=self.ldg)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"], "sha256_mismatch")

    def test_edit_size_cap_and_binary_rejection(self) -> None:
        p = self.root / "oversize.txt"
        p.write_text("hello world\n" * 50, encoding="utf-8")
        too_big = edit.edit_block(p, "hello", "bye", max_bytes=64, ledger=self.ldg)
        self.assertFalse(too_big["ok"])
        self.assertFalse(too_big["applied"])
        self.assertEqual(too_big["error"], "file_too_large")

        bin_p = self.root / "data.bin"
        bin_p.write_bytes(b"abc\x00def")
        bin_res = edit.edit_block(bin_p, "abc", "xyz", ledger=self.ldg)
        self.assertFalse(bin_res["ok"])
        self.assertEqual(bin_res["error"], "binary_file")

    def test_two_phase_prepare_failure_leaves_file_untouched(self) -> None:
        from unittest.mock import patch

        p = self.root / "safe.txt"
        p.write_text("before_val", encoding="utf-8")

        # If prepare_mutation raises (e.g. SQLite disk full), disk file is NOT touched
        with patch.object(self.ldg, "prepare_mutation", side_effect=RuntimeError("db failure")):
            with self.assertRaises(RuntimeError):
                edit.edit_block(p, "before_val", "after_val", ledger=self.ldg)
        self.assertEqual(p.read_text(encoding="utf-8"), "before_val")

        # If atomic_write_bytes raises after prepare_mutation, entry is aborted and not undoable
        with patch("gne.fs.atomic_write_bytes", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                edit.edit_block(p, "before_val", "after_val", ledger=self.ldg)
        self.assertEqual(p.read_text(encoding="utf-8"), "before_val")
        self.assertEqual(self.ldg.stats()["active_undo_entries"], 0)

    def test_ledger_blob_cap_matches_edit_cap_and_rejects_unpersisted_preimage(self) -> None:
        from gne import fs

        default_ldg = ledger.Ledger(self.root / "default_cap.sqlite3")
        self.assertEqual(default_ldg.max_blob_bytes, edit.DEFAULT_MAX_EDIT_BYTES)
        self.assertEqual(default_ldg.max_blob_bytes, 16 * 1024 * 1024)
        self.assertEqual(default_ldg.max_blob_total_bytes, 64 * 1024 * 1024)

        small_ldg = ledger.Ledger(self.root / "small_cap.sqlite3", max_blob_bytes=64)
        p = self.root / "exceeds_blob.txt"
        original = "hello_world_" * 10  # 120 bytes > 64-byte ledger cap
        p.write_text(original, encoding="utf-8", newline="\n")

        ed_res = edit.edit_block(p, "hello_world_", "bye_", expected_replacements=10, ledger=small_ldg)
        self.assertFalse(ed_res["ok"])
        self.assertFalse(ed_res["applied"])
        self.assertEqual(ed_res["error"], "preimage_exceeds_ledger_limit")
        self.assertEqual(p.read_text(encoding="utf-8"), original)

        wr_res = fs.write_file(p, "replaced", ledger=small_ldg)
        self.assertFalse(wr_res["ok"])
        self.assertFalse(wr_res["applied"])
        self.assertEqual(wr_res["error"], "preimage_exceeds_ledger_limit")
        self.assertEqual(p.read_text(encoding="utf-8"), original)

        with self.assertRaises(ValueError):
            small_ldg.prepare_mutation(
                op="edit",
                path=str(p),
                before_bytes=original.encode("utf-8"),
                after_bytes=b"x",
                require_before_blob=True,
            )


if __name__ == "__main__":
    unittest.main()
