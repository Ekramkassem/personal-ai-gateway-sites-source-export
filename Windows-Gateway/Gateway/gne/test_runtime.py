"""Unit tests for Gateway/gne/runtime.py (no subprocesses required)."""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

_GATEWAY_DIR = str(Path(__file__).resolve().parent.parent)
if _GATEWAY_DIR not in sys.path:
    sys.path.insert(0, _GATEWAY_DIR)

from gne import runtime  # noqa: E402


class RuntimeTests(unittest.TestCase):
    def test_build_child_environment_preserves_windows_keys(self) -> None:
        env = runtime.build_child_environment(extra_env={"path": os.environ.get("PATH", ""), "GNE_TEST_VAR": "ok"})
        upper_keys = {k.upper(): k for k in env}
        self.assertIn("PATHEXT", upper_keys)
        self.assertIn("PROGRAMDATA", upper_keys)
        self.assertIn("PSMODULEPATH", upper_keys)
        self.assertIn("SYSTEMROOT", upper_keys)
        self.assertEqual(env["GNE_TEST_VAR"], "ok")
        # Case-insensitive override must not produce duplicate PATH/path keys on Windows.
        path_keys = [k for k in env if k.upper() == "PATH"]
        self.assertEqual(len(path_keys), 1)

        with patch.dict(os.environ, {"GNE_TMP_KEY": "1"}):
            removed = runtime.build_child_environment(remove_vars=["gne_tmp_key"])
            self.assertNotIn("GNE_TMP_KEY", removed)

    def test_encode_windows_env_block_preserves_drive_cwd_entries_first(self) -> None:
        raw_env = {
            "PATH": r"C:\Windows\System32",
            "0_FIRST_ALPHA": "zero",
            "=C:": r"C:\Users\YOSIF\Work",
            "=D:": r"D:\Data",
            "PATHEXT": ".COM;.EXE",
        }
        block = runtime.encode_windows_env_block(raw_env)
        self.assertTrue(block.endswith(b"\x00\x00\x00\x00"))
        text = block.decode("utf-16-le")
        entries = text[:-2].split("\x00")
        self.assertEqual(entries[0], r"=C:=C:\Users\YOSIF\Work")
        self.assertEqual(entries[1], r"=D:=D:\Data")
        self.assertEqual(entries[2], "0_FIRST_ALPHA=zero")
        self.assertEqual(entries[3], r"PATH=C:\Windows\System32")
        self.assertEqual(entries[4], "PATHEXT=.COM;.EXE")

        with self.assertRaises(ValueError):
            runtime.encode_windows_env_block({"BAD=KEY": "1"})
        with self.assertRaises(ValueError):
            runtime.encode_windows_env_block({"OK": "bad\x00val"})

    def test_normalize_argv_and_resolve_executable(self) -> None:
        with self.assertRaises(TypeError):
            runtime.normalize_argv("echo hello")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            runtime.normalize_argv(b"echo hello")  # type: ignore[arg-type]

        norm = runtime.normalize_argv([Path("a/b"), "-Flag"])
        self.assertEqual(norm, [os.path.join("a", "b"), "-Flag"])

        exe_path = Path(getattr(sys, "_base_executable", sys.executable))
        self.assertEqual(Path(runtime.resolve_executable(exe_path)), exe_path.resolve())
        resolved_ps = runtime.resolve_executable("powershell.exe")
        self.assertTrue(resolved_ps.lower().endswith("powershell.exe"))

    def test_prepare_powershell_argv_bootstrap(self) -> None:
        ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"

        cmd_args, did = runtime.prepare_powershell_argv(
            ps, ["-NoProfile", "-Command", "Write-Output 'hi'"]
        )
        self.assertTrue(did)
        self.assertIn("OutputEncoding", cmd_args[2])
        self.assertTrue(cmd_args[2].endswith("Write-Output 'hi'"))

        inter_args, did_inter = runtime.prepare_powershell_argv(ps, ["-NoLogo", "-NoProfile"])
        self.assertTrue(did_inter)
        self.assertEqual(inter_args[:3], ["-NoLogo", "-NoProfile", "-NoExit"])
        self.assertEqual(inter_args[3], "-Command")

        file_args, did_file = runtime.prepare_powershell_argv(ps, ["-File", "script.ps1"])
        self.assertFalse(did_file)
        self.assertEqual(file_args, ["-File", "script.ps1"])

        enc_args, did_enc = runtime.prepare_powershell_argv(ps, ["-EncodedCommand", "AAAA"])
        self.assertFalse(did_enc)
        self.assertEqual(enc_args, ["-EncodedCommand", "AAAA"])

        stdin_args, did_stdin = runtime.prepare_powershell_argv(ps, ["-Command", "-"])
        self.assertFalse(did_stdin)
        self.assertEqual(stdin_args, ["-Command", "-"])

        py_args, did_py = runtime.prepare_powershell_argv(sys.executable, ["-c", "print(1)"])
        self.assertFalse(did_py)
        self.assertEqual(py_args, ["-c", "print(1)"])

        # Bare positional PowerShell commands must convert to explicit -Command (NO -NoExit).
        bare_args, did_bare = runtime.prepare_powershell_argv(ps, ["Write-Output", "hi"])
        self.assertTrue(did_bare)
        self.assertEqual(bare_args[0], "-Command")
        self.assertNotIn("-NoExit", bare_args)
        self.assertTrue(bare_args[1].endswith("Write-Output"))
        self.assertEqual(bare_args[2], "hi")

        pref_args, did_pref = runtime.prepare_powershell_argv(
            ps, ["-ExecutionPolicy", "Bypass", "Write-Output", "'مرحبا'"]
        )
        self.assertTrue(did_pref)
        self.assertEqual(pref_args[:3], ["-ExecutionPolicy", "Bypass", "-Command"])
        self.assertNotIn("-NoExit", pref_args)
        self.assertEqual(pref_args[-1], "'مرحبا'")

        # Value switch with no positional command still enters interactive -NoExit bootstrap.
        val_inter, did_val = runtime.prepare_powershell_argv(ps, ["-ExecutionPolicy", "Bypass"])
        self.assertTrue(did_val)
        self.assertEqual(val_inter[:3], ["-ExecutionPolicy", "Bypass", "-NoExit"])
        self.assertEqual(val_inter[3], "-Command")

    def test_batch_script_wrapper_and_quoting(self) -> None:
        self.assertTrue(runtime.is_batch_script(r"C:\Program Files\nodejs\npm.cmd"))
        self.assertTrue(runtime.is_batch_script("build.BAT"))
        self.assertFalse(runtime.is_batch_script("python.exe"))

        cmd_exe = runtime.resolve_cmd_exe()
        self.assertTrue(cmd_exe.lower().endswith("cmd.exe"))

        script = r"C:\dir with spaces\test script.cmd"
        app, cmdline, wrapped = runtime.prepare_launch_command(
            script, ["arg with spaces", "a&b", "plain"]
        )
        self.assertTrue(wrapped)
        self.assertEqual(app, cmd_exe)
        self.assertIn(" /d /s /c ", cmdline)
        self.assertIn(f'"{script}"', cmdline)
        self.assertIn('"arg with spaces"', cmdline)
        self.assertIn('"a&b"', cmdline)

        with self.assertRaises(ValueError):
            runtime.quote_cmd_arg("bad\narg")

    def test_python_encoding_defaults_scoped_without_overwriting(self) -> None:
        self.assertTrue(runtime.is_python_executable(r"C:\Python312\python.exe"))
        self.assertTrue(runtime.is_python_executable("python3.12"))
        self.assertFalse(runtime.is_python_executable("powershell.exe"))
        self.assertFalse(runtime.is_python_executable("node.exe"))

        base = {"PATH": r"C:\Windows"}
        py_env, applied = runtime.apply_python_encoding_defaults("python.exe", base)
        self.assertTrue(applied)
        self.assertEqual(py_env["PYTHONUTF8"], "1")
        self.assertEqual(py_env["PYTHONIOENCODING"], "utf-8")

        custom = {"PATH": r"C:\Windows", "PYTHONUTF8": "0", "pythonioencoding": "latin-1"}
        kept, applied_kept = runtime.apply_python_encoding_defaults("python.exe", custom)
        self.assertFalse(applied_kept)
        self.assertEqual(kept["PYTHONUTF8"], "0")
        self.assertEqual(kept["pythonioencoding"], "latin-1")

        ps_env, applied_ps = runtime.apply_python_encoding_defaults("powershell.exe", base)
        self.assertFalse(applied_ps)
        self.assertNotIn("PYTHONUTF8", ps_env)
        self.assertNotIn("PYTHONIOENCODING", ps_env)

    def test_incremental_utf8_and_split_boundaries(self) -> None:
        sample = "مرحبا_αβ_€_🚀"
        raw = sample.encode("utf-8")
        dec = runtime.IncrementalUtf8Decoder()
        parts = [dec.decode(raw[i : i + 1], final=False) for i in range(len(raw))]
        parts.append(dec.decode(b"", final=True))
        self.assertEqual("".join(parts), sample)

        # Split right inside the 4-byte rocket emoji.
        prefix, rem = runtime.split_complete_utf8(raw[:-1], final=False)
        self.assertEqual(prefix.decode("utf-8"), "مرحبا_αβ_€_")
        self.assertEqual(rem, raw[-4:-1])

    def test_bounded_ring_bounds_pagination_and_eviction(self) -> None:
        self.assertEqual(runtime.DEFAULT_RING_BYTES, 2 * 1024 * 1024)
        self.assertEqual(runtime.MAX_RING_BYTES, 4 * 1024 * 1024)
        with self.assertRaises(ValueError):
            runtime.BoundedByteRing(runtime.MIN_RING_BYTES - 1)
        with self.assertRaises(ValueError):
            runtime.BoundedByteRing(runtime.MAX_RING_BYTES + 1)

        ring = runtime.BoundedByteRing(4096)
        payload = "مرحبا_αβ_🚀"
        ring.append(payload.encode("utf-8"))
        ring.mark_eof()

        collected = []
        cursor = 0
        while True:
            page = ring.read_text(cursor=cursor, max_bytes=5)
            collected.append(page["text"])
            cursor = page["next_cursor"]
            if not page["has_more"]:
                break
        self.assertEqual("".join(collected), payload)
        self.assertNotIn("\ufffd", "".join(collected))

        # Tiny max_bytes (1..3) across 2/3/4-byte UTF-8 must still make forward progress
        # both before EOF and after EOF without stalling at cursor=0.
        tiny_payload = "مرحبا_€_🚀A"
        for chunk_cap in (1, 2, 3):
            tiny_ring = runtime.BoundedByteRing(4096)
            tiny_ring.append(tiny_payload.encode("utf-8"))
            parts = []
            cur = 0
            while cur < tiny_ring.total_bytes:
                step = tiny_ring.read_text(cursor=cur, max_bytes=chunk_cap)
                self.assertGreater(step["next_cursor"], cur)
                parts.append(step["text"])
                cur = step["next_cursor"]
            self.assertEqual("".join(parts), tiny_payload)
            self.assertNotIn("\ufffd", "".join(parts))

            tiny_ring.mark_eof()
            eof_parts = []
            cur = 0
            while True:
                step = tiny_ring.read_text(cursor=cur, max_bytes=chunk_cap)
                if step["bytes_read"] > 0:
                    self.assertGreater(step["next_cursor"], cur)
                eof_parts.append(step["text"])
                cur = step["next_cursor"]
                if not step["has_more"]:
                    break
            self.assertEqual("".join(eof_parts), tiny_payload)

        # Eviction beyond 4096 bytes lands mid-character if unaligned; must re-sync UTF-8.
        ring2 = runtime.BoundedByteRing(4096)
        unit = "م".encode("utf-8")  # 2-byte UTF-8 sequence
        ring2.append(b"X")  # odd offset shift
        ring2.append(unit * 2500)  # 5000 bytes > 4096
        snap = ring2.read_text(cursor=0, max_bytes=8192)
        self.assertTrue(snap["truncated"])
        self.assertGreater(snap["dropped_bytes"], 0)
        self.assertNotIn("\ufffd", snap["text"])
        self.assertTrue(snap["text"].startswith("م"))

        # Cursor beyond total_bytes must clamp cleanly to total_bytes.
        beyond = ring2.read_text(cursor=999999, max_bytes=64)
        self.assertEqual(beyond["requested_cursor"], 999999)
        self.assertEqual(beyond["cursor"], ring2.total_bytes)
        self.assertEqual(beyond["next_cursor"], ring2.total_bytes)
        self.assertEqual(beyond["bytes_read"], 0)
        self.assertFalse(beyond["has_more"])

    def test_strip_ansi_and_detect_repl_prompt(self) -> None:
        conpty_ps = "\x1b[2J\x1b[m\x1b[H\x1b]0;PowerShell\x07\x1b[?25hPS C:\\Users\\YOSIF> "
        self.assertEqual(runtime.strip_ansi(conpty_ps), "PS C:\\Users\\YOSIF> ")
        ps_prompt = runtime.detect_repl_prompt(conpty_ps)
        self.assertTrue(ps_prompt["detected"])
        self.assertEqual(ps_prompt["kind"], "powershell")

        py_prompt = runtime.detect_repl_prompt("hello\r\n>>> ")
        self.assertTrue(py_prompt["detected"])
        self.assertEqual(py_prompt["kind"], "python")

        cmd_prompt = runtime.detect_repl_prompt("C:\\Windows\\System32>")
        self.assertTrue(cmd_prompt["detected"])
        self.assertEqual(cmd_prompt["kind"], "cmd")

        custom = runtime.detect_repl_prompt("gne-ready$ ", custom_pattern=r"gne-ready\$ $")
        self.assertTrue(custom["detected"])
        self.assertEqual(custom["kind"], "custom")

        none_prompt = runtime.detect_repl_prompt("plain output line\r\nstill running")
        self.assertFalse(none_prompt["detected"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
