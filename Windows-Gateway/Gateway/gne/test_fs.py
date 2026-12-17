"""Unit tests for Gateway/gne/fs.py."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

GATEWAY_DIR = str(Path(__file__).resolve().parent.parent)
if GATEWAY_DIR not in sys.path:
    sys.path.insert(0, GATEWAY_DIR)

from gne import fs, ledger  # noqa: E402


def _make_winerror(code: int, msg: str = "transient") -> PermissionError:
    exc = PermissionError(msg)
    exc.winerror = code  # type: ignore[attr-defined]
    return exc


class TestFs(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.test_ledger = ledger.Ledger(self.root / "ledger.sqlite3")

    def test_owner_local_authority_outside_repo_and_forward_bounded_read(self) -> None:
        p = self.root / "lines.txt"
        lines = [f"line-{i:04d}\n" for i in range(50)]
        p.write_text("".join(lines), encoding="utf-8", newline="\n")

        res = fs.read_file(p, offset=10, length=5, max_bytes=1024)
        self.assertTrue(res["ok"])
        self.assertEqual(res["lines_returned"], 5)
        self.assertEqual(res["content"], "".join(lines[10:15]))
        self.assertTrue(res["truncated"])

        bounded = fs.read_file(p, offset=0, length=100, max_bytes=20)
        self.assertTrue(bounded["ok"])
        self.assertEqual(bounded["bytes_read"], 20)
        self.assertTrue(bounded["truncated"])

    def test_reverse_seek_negative_offset_tail_large_file(self) -> None:
        p = self.root / "big.log"
        # > 150 KiB so multiple 64 KiB reverse-seek chunks are exercised
        total_lines = 4000
        body = "".join(f"log-entry-{i:05d}-padding-0123456789abcdef\n" for i in range(total_lines))
        p.write_bytes(body.encode("utf-8"))

        res = fs.read_file(p, offset=-5, length=20, max_bytes=1048576)
        self.assertTrue(res["ok"])
        self.assertTrue(res["reverse_seek"])
        self.assertEqual(res["lines_returned"], 5)
        expected = "".join(f"log-entry-{i:05d}-padding-0123456789abcdef\n" for i in range(total_lines - 5, total_lines))
        self.assertEqual(res["content"], expected)

        # File without trailing newline
        p2 = self.root / "no_nl.txt"
        p2.write_bytes(b"a\nb\nc\nd")
        res2 = fs.read_file(p2, offset=-2, length=10)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["content"], "c\nd")

        # Negative byte_offset
        res3 = fs.read_file(p2, byte_offset=-3, max_bytes=10)
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["content"], "c\nd")

    def test_reverse_seek_utf16_bom(self) -> None:
        p = self.root / "utf16.txt"
        text = "alpha\r\nbeta\r\ngamma\r\ndelta\r\n"
        p.write_bytes(b"\xff\xfe" + text.encode("utf-16-le"))
        res = fs.read_file(p, offset=-2, length=10)
        self.assertTrue(res["ok"])
        self.assertEqual(res["bom"], "utf-16-le")
        self.assertEqual(res["encoding"], "utf-16-le")
        self.assertEqual(res["content"], "gamma\r\ndelta\r\n")

    def test_read_multiple_files_budget_and_partial_errors(self) -> None:
        f1 = self.root / "a.txt"
        f2 = self.root / "b.txt"
        f3 = self.root / "missing.txt"
        f1.write_text("1234567890", encoding="utf-8")
        f2.write_text("abcdefghij", encoding="utf-8")

        res = fs.read_multiple_files([f1, f3, f2], max_bytes_each=6, total_max_bytes=10)
        self.assertFalse(res["ok"])
        self.assertEqual(res["count"], 3)
        self.assertEqual(res["succeeded"], 2)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["files"][0]["content"], "123456")
        self.assertFalse(res["files"][1]["ok"])
        self.assertEqual(res["files"][2]["content"], "abcd")

    def test_write_preserves_bom_and_crlf_lf_and_expected_sha(self) -> None:
        p_crlf = self.root / "win.txt"
        p_crlf.write_bytes(b"\xef\xbb\xbfone\r\ntwo\r\n")

        info_res = fs.read_file(p_crlf)
        self.assertEqual(info_res["bom"], "utf-8-bom")
        self.assertEqual(info_res["newline"], "crlf")

        # Write with LF input; should preserve UTF-8 BOM and CRLF
        w1 = fs.write_file(p_crlf, "alpha\nbeta\n", ledger=self.test_ledger, run_id="run-1")
        self.assertTrue(w1["ok"])
        self.assertEqual(w1["bom"], "utf-8-bom")
        self.assertEqual(w1["newline"], "crlf")
        self.assertEqual(p_crlf.read_bytes(), b"\xef\xbb\xbfalpha\r\nbeta\r\n")

        # expected_sha256 mismatch rejects write without touching file
        bad = fs.write_file(p_crlf, "overwrite", expected_sha256="0" * 64, ledger=self.test_ledger)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"], "sha256_mismatch")
        self.assertEqual(p_crlf.read_bytes(), b"\xef\xbb\xbfalpha\r\nbeta\r\n")

        # UTF-16LE + LF preservation
        p_u16 = self.root / "u16.txt"
        p_u16.write_bytes(b"\xff\xfe" + "line1\nline2\n".encode("utf-16-le"))
        w2 = fs.write_file(p_u16, "x\r\ny\r\n", ledger=self.test_ledger)
        self.assertTrue(w2["ok"])
        self.assertEqual(w2["bom"], "utf-16-le")
        self.assertEqual(w2["newline"], "lf")
        self.assertEqual(p_u16.read_bytes(), b"\xff\xfe" + "x\ny\n".encode("utf-16-le"))

    def test_retry_transient_winerror_5_and_32(self) -> None:
        calls = {"n": 0}
        sleeps: list[float] = []

        def flaky() -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                raise _make_winerror(32, "sharing violation")
            if calls["n"] == 2:
                raise _make_winerror(5, "access denied")
            return "ok"

        out = fs.retry_win32_transient(flaky, max_attempts=4, base_delay=0.01, sleep_fn=sleeps.append)
        self.assertEqual(out, "ok")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(len(sleeps), 2)

        # Non-transient OSError should not be retried
        calls2 = {"n": 0}

        def non_transient() -> str:
            calls2["n"] += 1
            exc = FileNotFoundError("gone")
            exc.winerror = 2  # type: ignore[attr-defined]
            raise exc

        with self.assertRaises(FileNotFoundError):
            fs.retry_win32_transient(non_transient, max_attempts=5, sleep_fn=sleeps.append)
        self.assertEqual(calls2["n"], 1)

    @unittest.skipUnless(os.name == "nt", "Windows long path test")
    def test_windows_long_paths(self) -> None:
        deep = self.root / ("sub_" + "a" * 90) / ("sub_" + "b" * 90) / ("sub_" + "c" * 90)
        target = deep / ("file_" + "d" * 60 + ".txt")
        self.assertGreater(len(str(target)), 300)

        w = fs.write_file(target, "long-path-ok\n", ledger=self.test_ledger)
        self.assertTrue(w["ok"])
        info = fs.get_file_info(target)
        self.assertTrue(info["exists"])
        self.assertTrue(info["is_file"])
        rd = fs.read_file(target)
        self.assertTrue(rd["ok"])
        self.assertEqual(rd["content"], "long-path-ok\n")
        ls = fs.list_directory(deep)
        self.assertTrue(ls["ok"])
        self.assertEqual(ls["count"], 1)

        moved = deep / ("moved_" + "e" * 60 + ".txt")
        mv = fs.move_file(target, moved, ledger=self.test_ledger)
        self.assertTrue(mv["ok"])
        self.assertTrue(fs.get_file_info(moved)["exists"])
        self.assertFalse(fs.get_file_info(target)["exists"])

    def test_reparse_classification_cloud_and_offline_hydration(self) -> None:
        cloud_hydrated = fs.classify_reparse_point(
            fs.FILE_ATTRIBUTE_ARCHIVE | fs.FILE_ATTRIBUTE_REPARSE_POINT | fs.FILE_ATTRIBUTE_PINNED,
            fs.IO_REPARSE_TAG_CLOUD,
        )
        self.assertTrue(cloud_hydrated["is_cloud_placeholder"])
        self.assertEqual(cloud_hydrated["kind"], "cloud")
        self.assertFalse(cloud_hydrated["offline_hydration_required"])

        cloud_offline = fs.classify_reparse_point(
            fs.FILE_ATTRIBUTE_REPARSE_POINT | fs.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS | fs.FILE_ATTRIBUTE_OFFLINE,
            0x9000101A,
        )
        self.assertTrue(cloud_offline["is_cloud_placeholder"])
        self.assertTrue(cloud_offline["offline_hydration_required"])

        appexec = fs.classify_reparse_point(
            fs.FILE_ATTRIBUTE_REPARSE_POINT,
            fs.IO_REPARSE_TAG_APPEXECLINK,
        )
        self.assertEqual(appexec["kind"], "appexeclink")
        self.assertFalse(appexec["is_symlink_or_junction"])

        # Reading an offline cloud file works by default (not blanket-rejected),
        # reports offline_hydration=True, and rejects only when reject_offline=True.
        sample = self.root / "cloud.txt"
        sample.write_text("hydrated content", encoding="utf-8")
        fake_info = fs.get_file_info(sample)
        fake_info["kind"] = "cloud_file"
        fake_info["offline_hydration_required"] = True
        fake_info["reparse"]["is_cloud_placeholder"] = True
        fake_info["reparse"]["kind"] = "cloud"
        fake_info["reparse"]["offline_hydration_required"] = True

        with patch.object(fs, "get_file_info", return_value=fake_info):
            allowed = fs.read_file(sample)
            self.assertTrue(allowed["ok"])
            self.assertTrue(allowed["offline_hydration"])
            with self.assertRaises(fs.OfflineHydrationError):
                fs.read_file(sample, reject_offline=True)

    @unittest.skipUnless(os.name == "nt", "Windows junction loop test")
    def test_directory_junction_loop_avoidance(self) -> None:
        outer = self.root / "tree"
        inner = outer / "sub"
        inner.mkdir(parents=True)
        (inner / "note.txt").write_text("hi", encoding="utf-8")
        junc = inner / "loop_back"

        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junc), str(outer)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        junc_info = fs.get_file_info(junc)
        self.assertTrue(junc_info["exists"])
        self.assertEqual(junc_info["kind"], "junction")
        self.assertTrue(junc_info["is_symlink"])

        listed = fs.list_directory(outer, recursive=True, follow_symlinks=True, max_entries=100)
        self.assertTrue(listed["ok"])
        self.assertGreaterEqual(listed["loops_detected"], 1)
        loop_entries = [e for e in listed["entries"] if e.get("loop_detected")]
        self.assertTrue(loop_entries)

    def test_move_file_overwrite_and_cross_device_fallback(self) -> None:
        src = self.root / "src.txt"
        dst = self.root / "dst.txt"
        src.write_text("from-src", encoding="utf-8")
        dst.write_text("existing-dst", encoding="utf-8")

        denied = fs.move_file(src, dst, overwrite=False, ledger=self.test_ledger)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error"], "destination_exists")

        # Force EXDEV on os.replace to exercise cross-device atomic fallback
        exdev = OSError("cross-device")
        exdev.errno = 18  # EXDEV
        with patch("gne.fs.os.replace", side_effect=[exdev, None]) as _mock_rep:
            # Simpler: patch os.replace only for src->dst, let atomic_write_bytes use real os.replace
            pass

        real_replace = os.replace
        calls = {"n": 0}

        def replace_exdev_first(a: str, b: str) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                err = OSError("cross-device")
                err.errno = 18
                raise err
            real_replace(a, b)

        with patch("gne.fs.os.replace", side_effect=replace_exdev_first):
            moved = fs.move_file(src, dst, overwrite=True, ledger=self.test_ledger, run_id="mv-1")
        self.assertTrue(moved["ok"])
        self.assertTrue(moved["cross_device"])
        self.assertFalse(src.exists())
        self.assertEqual(dst.read_text(encoding="utf-8"), "from-src")


if __name__ == "__main__":
    unittest.main()
