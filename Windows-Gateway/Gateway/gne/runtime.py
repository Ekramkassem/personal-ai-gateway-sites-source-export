"""Runtime utilities for GNE: environment, path/argv safety, PowerShell UTF-8 bootstrap,
incremental UTF-8 decoding, bounded 2-4 MiB per-session ring buffer, and REPL prompt detection.

Zero import side effects: does not import gateway_v*, workflow, or start processes.
"""

from __future__ import annotations

import codecs
from collections import deque
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Iterable, Mapping, Sequence

DEFAULT_RING_BYTES = 2 * 1024 * 1024
MIN_RING_BYTES = 4 * 1024
MAX_RING_BYTES = 4 * 1024 * 1024
DEFAULT_READ_MAX_BYTES = 65536
_TAIL_TEXT_MAX_CHARS = 4096

POWERSHELL_UTF8_BOOTSTRAP = (
    "try { "
    "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) "
    "} catch {}; "
    "$OutputEncoding = [System.Text.UTF8Encoding]::new($false)"
)

_WINDOWS_ESSENTIAL_DEFAULTS: dict[str, str] = {
    "PATHEXT": ".COM;.EXE;.BAT;.CMD;.VBS;.VBE;.JS;.JSE;.WSF;.WSH;.MSC;.CPL",
    "ProgramData": r"C:\ProgramData",
    "PSModulePath": (
        r"C:\Program Files\WindowsPowerShell\Modules;"
        r"C:\Windows\system32\WindowsPowerShell\v1.0\Modules"
    ),
    "SystemRoot": r"C:\Windows",
}

_POWERSHELL_SKIP_FLAGS = frozenset({
    "-file",
    "-f",
    "-encodedcommand",
    "-encodedarguments",
    "-enc",
    "-ec",
    "-e",
    "-version",
    "-v",
    "-help",
    "-?",
    "/?",
})
_POWERSHELL_COMMAND_FLAGS = frozenset({"-command", "-c"})
_POWERSHELL_NONINTERACTIVE_FLAGS = frozenset({"-noninteractive", "-noni"})
_POWERSHELL_NOEXIT_FLAGS = frozenset({"-noexit", "-noe"})
_POWERSHELL_BOOL_FLAGS = frozenset({
    "-nologo",
    "-nol",
    "-noprofile",
    "-nop",
    "-noexit",
    "-noe",
    "-noninteractive",
    "-noni",
    "-sta",
    "-mta",
    "-importsystemmodules",
})
_POWERSHELL_VALUE_FLAGS = frozenset({
    "-executionpolicy",
    "-ep",
    "-ex",
    "-windowstyle",
    "-w",
    "-win",
    "-inputformat",
    "-if",
    "-inp",
    "-outputformat",
    "-of",
    "-out",
    "-psconsolefile",
    "-psc",
    "-configurationname",
    "-config",
    "-custompipename",
    "-workingdirectory",
    "-wd",
    "-settingsfile",
})
_BATCH_EXTENSIONS = frozenset({".bat", ".cmd"})
_CMD_META_CHARS = frozenset('&|<>()^!;')
_PYTHON_EXE_RE = re.compile(
    r"^(?:pythonw?(?:\d+(?:\.\d+)*)?|pypy3?)(?:\.exe)?$",
    re.IGNORECASE,
)

_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ESC_2BYTE_RE = re.compile(r"\x1b[@-Z\\-_]")
_BEL_RE = re.compile(r"\x07+")

_PROMPT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("powershell", re.compile(r"^PS(?: [^\r\n>]{1,260})?>\s?$")),
    ("python", re.compile(r"^(?:>>>|\.\.\.)\s?$")),
    ("cmd", re.compile(r"^[A-Za-z]:\\[^\r\n>]{0,260}>\s?$")),
    ("db_repl", re.compile(r"^(?:sqlite>|mysql>|postgres[=#]>?)\s?$")),
    ("generic_repl", re.compile(r"^>\s?$")),
    ("posix_shell", re.compile(r"^[^\r\n]{0,120}[\$#]\s?$")),
)


def _validate_no_nul(value: str, label: str) -> str:
    if "\x00" in value:
        raise ValueError(f"{label} must not contain NUL bytes")
    return value


def _validate_env_key(key: str) -> str:
    k = _validate_no_nul(key, "environment key")
    if not k:
        raise ValueError(f"Invalid environment variable name: {k!r}")
    if k.startswith("="):
        # Windows per-drive current-directory entries like '=C:' start with '='.
        if len(k) < 2 or "=" in k[1:]:
            raise ValueError(f"Invalid environment variable name: {k!r}")
    elif "=" in k:
        raise ValueError(f"Invalid environment variable name: {k!r}")
    return k


def build_child_environment(
    extra_env: Mapping[str, str] | None = None,
    remove_vars: Iterable[str] | None = None,
) -> dict[str, str]:
    """Copy the current process environment, preserving PATHEXT, ProgramData, PSModulePath, etc.

    On Windows, merges overrides and removals case-insensitively so keys like Path/PATH
    never duplicate. Never strips environment variables using workflow.env().
    """
    is_nt = os.name == "nt"
    env: dict[str, str] = {}
    upper_index: dict[str, str] = {}

    for k, v in os.environ.items():
        env[k] = v
        if is_nt:
            upper_index.setdefault(k.upper(), k)

    if is_nt:
        for key, fallback in _WINDOWS_ESSENTIAL_DEFAULTS.items():
            if key.upper() not in upper_index:
                env[key] = fallback
                upper_index[key.upper()] = key

    if remove_vars is not None:
        for raw_key in remove_vars:
            if not isinstance(raw_key, str):
                raise TypeError("remove_vars entries must be str")
            key = _validate_no_nul(raw_key, "environment variable name")
            if is_nt:
                existing = upper_index.pop(key.upper(), None)
                if existing is not None:
                    env.pop(existing, None)
            else:
                env.pop(key, None)

    if extra_env is not None:
        for raw_k, raw_v in extra_env.items():
            if not isinstance(raw_k, str) or not isinstance(raw_v, str):
                raise TypeError("extra_env keys and values must be str")
            k = _validate_env_key(raw_k)
            v = _validate_no_nul(raw_v, "environment value")
            if is_nt:
                existing = upper_index.get(k.upper())
                if existing is not None and existing != k:
                    env.pop(existing, None)
                upper_index[k.upper()] = k
            env[k] = v

    return env


def encode_windows_env_block(env: Mapping[str, str]) -> bytes:
    """Encode a mapping as a Windows UTF-16LE sorted environment block."""
    items: list[tuple[str, str]] = []
    for raw_k, raw_v in env.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            raise TypeError("environment keys and values must be str")
        k = _validate_env_key(raw_k)
        v = _validate_no_nul(raw_v, "environment value")
        items.append((k, v))

    # Preserve Windows '=C:' drive-cwd entries sorted before regular variables.
    items.sort(key=lambda kv: (0 if kv[0].startswith("=") else 1, kv[0].upper()))
    if not items:
        return "\0\0".encode("utf-16-le")
    block = "\0".join(f"{k}={v}" for k, v in items) + "\0\0"
    return block.encode("utf-16-le")


def normalize_path(path: str | os.PathLike[str] | None) -> str | None:
    """Accept str, Path/os.PathLike, or None; reject bytes and NUL characters."""
    if path is None:
        return None
    if isinstance(path, (bytes, bytearray)):
        raise TypeError("Path argument must be str or os.PathLike, not bytes")
    text = os.fspath(path)
    if not isinstance(text, str):
        raise TypeError("PathLike.__fspath__ must return str")
    return _validate_no_nul(text, "path")


def normalize_argv(argv: Sequence[str | os.PathLike[str]] | None) -> list[str]:
    """Validate and normalize argv to list[str]; forbids raw command strings (no shell=True)."""
    if argv is None:
        return []
    if isinstance(argv, (str, bytes, bytearray)):
        raise TypeError("argv must be a sequence of arguments, not a shell command string")
    result: list[str] = []
    for idx, item in enumerate(argv):
        if isinstance(item, (bytes, bytearray)):
            raise TypeError(f"argv[{idx}] must be str or os.PathLike, not bytes")
        if isinstance(item, str):
            val = item
        else:
            val = os.fspath(item)
            if not isinstance(val, str):
                raise TypeError(f"argv[{idx}] must resolve to str")
        result.append(_validate_no_nul(val, f"argv[{idx}]"))
    return result


def _get_env_case_insensitive(env: Mapping[str, str], name: str, default: str = "") -> str:
    if name in env:
        return env[name]
    target = name.upper()
    for k, v in env.items():
        if k.upper() == target:
            return v
    return default


def _has_path_prefix(exe_str: str) -> bool:
    return (
        "/" in exe_str
        or "\\" in exe_str
        or (len(exe_str) >= 2 and exe_str[1] == ":")
        or exe_str.startswith(".")
    )


def _windows_pathext_list(env: Mapping[str, str]) -> list[str]:
    raw = _get_env_case_insensitive(env, "PATHEXT", _WINDOWS_ESSENTIAL_DEFAULTS["PATHEXT"])
    exts = [e.strip() for e in raw.split(";") if e.strip()]
    if ".EXE" not in [e.upper() for e in exts]:
        exts.append(".EXE")
    return exts


def resolve_executable(
    executable: str | os.PathLike[str],
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve an executable path or command name using PATH and PATHEXT without shell=True."""
    exe_str = normalize_path(executable)
    if not exe_str or not exe_str.strip():
        raise ValueError("executable must be a non-empty path or command name")

    search_env = env if env is not None else build_child_environment()
    is_nt = os.name == "nt"

    if _has_path_prefix(exe_str):
        candidate = Path(exe_str)
        if candidate.is_file():
            return str(candidate.resolve())
        if is_nt and not candidate.suffix:
            for ext in _windows_pathext_list(search_env):
                with_ext = Path(exe_str + ext)
                if with_ext.is_file():
                    return str(with_ext.resolve())
        raise FileNotFoundError(f"Executable not found: {exe_str}")

    path_val = _get_env_case_insensitive(search_env, "PATH", "")
    if is_nt:
        pathext = _windows_pathext_list(search_env)
        _, ext = os.path.splitext(exe_str)
        candidates = [exe_str] if ext else [exe_str + e for e in pathext] + [exe_str]
        for directory in path_val.split(os.pathsep):
            directory = directory.strip().strip('"')
            if not directory:
                continue
            for cand in candidates:
                full = os.path.join(directory, cand)
                if os.path.isfile(full):
                    return os.path.abspath(full)
    resolved = shutil.which(exe_str, path=path_val or None)
    if resolved:
        return resolved
    raise FileNotFoundError(f"Executable not found on PATH: {exe_str}")


def build_command_line(executable: str, argv: Sequence[str]) -> str:
    """Build a Win32 CreateProcess command line safely using subprocess.list2cmdline."""
    return subprocess.list2cmdline([executable, *argv])


def is_batch_script(executable: str | os.PathLike[str]) -> bool:
    """Return True if executable path ends with .bat or .cmd."""
    norm = normalize_path(executable)
    if not norm:
        return False
    _, ext = os.path.splitext(norm)
    return ext.lower() in _BATCH_EXTENSIONS


def resolve_cmd_exe(env: Mapping[str, str] | None = None) -> str:
    """Resolve Windows cmd.exe cleanly via ComSpec, System32, or PATH."""
    search_env = env if env is not None else build_child_environment()
    comspec = _get_env_case_insensitive(search_env, "COMSPEC", "")
    if comspec and os.path.isfile(comspec):
        return os.path.abspath(comspec)
    sys32_cmd = os.path.join(
        _get_env_case_insensitive(search_env, "SystemRoot", r"C:\Windows"),
        "System32",
        "cmd.exe",
    )
    if os.path.isfile(sys32_cmd):
        return os.path.abspath(sys32_cmd)
    return resolve_executable("cmd.exe", env=search_env)


def quote_cmd_arg(arg: str) -> str:
    """Quote a single argument for cmd.exe /d /s /c preserving spaces and metacharacters."""
    if not isinstance(arg, str):
        raise TypeError("batch argument must be str")
    _validate_no_nul(arg, "batch argument")
    if "\r" in arg or "\n" in arg:
        raise ValueError("Batch script arguments must not contain CR/LF characters")

    needquote = (not arg) or any(ch in arg for ch in (" ", "\t")) or any(
        ch in _CMD_META_CHARS for ch in arg
    )
    if not needquote and '"' not in arg:
        return arg

    # Build Windows command-line token with forced quotes when cmd metacharacters appear.
    parts: list[str] = ['"'] if needquote else []
    bs_buf: list[str] = []
    for ch in arg:
        if ch == "\\":
            bs_buf.append(ch)
        elif ch == '"':
            parts.extend(bs_buf * 2)
            bs_buf.clear()
            parts.append('\\"')
        else:
            if bs_buf:
                parts.extend(bs_buf)
                bs_buf.clear()
            parts.append(ch)
    if bs_buf:
        parts.extend(bs_buf * (2 if needquote else 1))
    if needquote:
        parts.append('"')
    return "".join(parts)


def build_batch_command_line(
    cmd_exe: str,
    script_path: str,
    argv: Sequence[str],
) -> str:
    """Wrap a .bat/.cmd script in `cmd.exe /d /s /c "..."` so CreateProcessW succeeds."""
    _validate_no_nul(script_path, "batch script path")
    if "\r" in script_path or "\n" in script_path or '"' in script_path:
        raise ValueError(f"Unsupported characters in batch script path: {script_path!r}")
    inner_tokens = [f'"{script_path}"', *(quote_cmd_arg(a) for a in argv)]
    inner = " ".join(inner_tokens)
    return f'"{cmd_exe}" /d /s /c "{inner}"'


def prepare_launch_command(
    executable: str,
    argv: Sequence[str],
    env: Mapping[str, str] | None = None,
) -> tuple[str, str, bool]:
    """Return (lpApplicationName, lpCommandLine, wrapped_via_cmd) for CreateProcessW."""
    if os.name == "nt" and is_batch_script(executable):
        cmd_exe = resolve_cmd_exe(env)
        return cmd_exe, build_batch_command_line(cmd_exe, executable, argv), True
    return executable, build_command_line(executable, argv), False


def is_windows_powershell(executable: str | os.PathLike[str]) -> bool:
    """Return True if executable refers to Windows PowerShell (powershell / powershell.exe)."""
    norm = normalize_path(executable)
    if not norm:
        return False
    name = os.path.basename(norm).lower()
    return name in {"powershell.exe", "powershell"}


def is_python_executable(executable: str | os.PathLike[str]) -> bool:
    """Return True if executable basename refers to a Python interpreter."""
    norm = normalize_path(executable)
    if not norm:
        return False
    name = os.path.basename(norm)
    return bool(_PYTHON_EXE_RE.match(name))


def apply_python_encoding_defaults(
    executable: str | os.PathLike[str],
    env: Mapping[str, str],
) -> tuple[dict[str, str], bool]:
    """Ensure PYTHONUTF8=1 and PYTHONIOENCODING=utf-8 for Python children unless caller set them."""
    updated = dict(env)
    if not is_python_executable(executable):
        return updated, False

    is_nt = os.name == "nt"
    existing_keys = {k.upper() for k in updated} if is_nt else set(updated)
    applied = False

    if ("PYTHONUTF8" if is_nt else "PYTHONUTF8") not in existing_keys:
        updated["PYTHONUTF8"] = "1"
        applied = True
    if ("PYTHONIOENCODING" if is_nt else "PYTHONIOENCODING") not in existing_keys:
        updated["PYTHONIOENCODING"] = "utf-8"
        applied = True
    return updated, applied


def _normalize_ps_switch(token: str) -> str:
    if token.startswith("/"):
        return "-" + token[1:].lower()
    return token.lower()


def prepare_powershell_argv(
    executable: str | os.PathLike[str],
    argv: Sequence[str],
    *,
    enable_bootstrap: bool = True,
) -> tuple[list[str], bool]:
    """Inject a PowerShell 5.1 UTF-8 encoding bootstrap when safe to do so.

    Handles explicit -Command/-c, bare positional commands (converting to explicit
    -Command without -NoExit), and interactive flag-only launches (-NoExit -Command).
    Leaves -File, -EncodedCommand, -Version, -Help, and -Command - untouched.
    """
    args = list(argv)
    if not enable_bootstrap or not is_windows_powershell(executable):
        return args, False

    has_noexit = False
    has_noninteractive = False
    i = 0
    while i < len(args):
        raw_tok = args[i]
        norm = _normalize_ps_switch(raw_tok)

        if ":" in norm and norm.startswith("-"):
            head, tail = norm.split(":", 1)
            if head in _POWERSHELL_SKIP_FLAGS:
                return args, False
            if head in _POWERSHELL_COMMAND_FLAGS:
                raw_tail = raw_tok.split(":", 1)[1]
                rest_lower = " ".join([raw_tail, *args[i + 1 :]]).lower()
                if raw_tail == "-" or "outputencoding" in rest_lower:
                    return args, False
                args[i] = f"{raw_tok.split(':', 1)[0]}:{POWERSHELL_UTF8_BOOTSTRAP}; {raw_tail}"
                return args, True
            if head in _POWERSHELL_VALUE_FLAGS:
                i += 1
                continue
            return args, False

        if norm in _POWERSHELL_SKIP_FLAGS:
            return args, False

        if norm in _POWERSHELL_COMMAND_FLAGS:
            if i + 1 >= len(args):
                return args, False
            script = args[i + 1]
            rest_lower = " ".join(args[i + 1 :]).lower()
            if script == "-" or "outputencoding" in rest_lower:
                return args, False
            args[i + 1] = f"{POWERSHELL_UTF8_BOOTSTRAP}; {script}"
            return args, True

        if norm in _POWERSHELL_BOOL_FLAGS:
            if norm in _POWERSHELL_NOEXIT_FLAGS:
                has_noexit = True
            if norm in _POWERSHELL_NONINTERACTIVE_FLAGS:
                has_noninteractive = True
            i += 1
            continue

        if norm in _POWERSHELL_VALUE_FLAGS:
            if i + 1 >= len(args):
                return args, False
            i += 2
            continue

        if raw_tok.startswith("-") or raw_tok.startswith("/"):
            return args, False

        # First positional argument: bare implicit PowerShell command (do NOT add -NoExit).
        rest_lower = " ".join(args[i:]).lower()
        if raw_tok == "-" or "outputencoding" in rest_lower:
            return args, False
        new_args = (
            args[:i]
            + ["-Command", f"{POWERSHELL_UTF8_BOOTSTRAP}; {raw_tok}"]
            + args[i + 1 :]
        )
        return new_args, True

    if has_noninteractive:
        return args, False

    if not has_noexit:
        args.append("-NoExit")
    args.extend(["-Command", POWERSHELL_UTF8_BOOTSTRAP])
    return args, True


class IncrementalUtf8Decoder:
    """Incremental UTF-8 decoder using replacement mode across chunk boundaries."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def decode(self, chunk: bytes, *, final: bool = False) -> str:
        if not chunk and not final:
            return ""
        return self._decoder.decode(chunk, final=final)

    def reset(self) -> None:
        self._decoder.reset()

    def pending_bytes(self) -> bytes:
        buf, _ = self._decoder.getstate()
        return buf


def split_complete_utf8(data: bytes, *, final: bool = False) -> tuple[bytes, bytes]:
    """Split data into (complete_utf8_prefix, incomplete_trailing_bytes)."""
    if final or not data:
        return data, b""
    dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
    dec.decode(data, final=False)
    pending, _ = dec.getstate()
    if not pending:
        return data, b""
    split_at = len(data) - len(pending)
    if split_at <= 0:
        return b"", data
    return data[:split_at], data[split_at:]


def skip_leading_utf8_continuations(data: bytes) -> tuple[bytes, int]:
    """Skip up to 3 leading UTF-8 continuation bytes (0x80..0xBF) after ring truncation."""
    skip = 0
    limit = min(3, len(data))
    while skip < limit and (data[skip] & 0xC0) == 0x80:
        skip += 1
    return (data[skip:] if skip else data), skip


class BoundedByteRing:
    """Thread-safe bounded 2-4 MiB output ring buffer with UTF-8-safe cursor pagination."""

    def __init__(self, capacity_bytes: int = DEFAULT_RING_BYTES) -> None:
        if isinstance(capacity_bytes, bool) or not isinstance(capacity_bytes, int):
            raise TypeError("capacity_bytes must be an int")
        if capacity_bytes < MIN_RING_BYTES or capacity_bytes > MAX_RING_BYTES:
            raise ValueError(
                f"capacity_bytes must be between {MIN_RING_BYTES} and {MAX_RING_BYTES}"
            )
        self.capacity_bytes = capacity_bytes
        self._chunks: deque[bytes] = deque()
        self._total_bytes = 0
        self._buffered_bytes = 0
        self._base_offset = 0
        self._eof = False
        self._tail_decoder = IncrementalUtf8Decoder()
        self._tail_text = ""
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    @property
    def base_offset(self) -> int:
        with self._lock:
            return self._base_offset

    @property
    def buffered_bytes(self) -> int:
        with self._lock:
            return self._buffered_bytes

    @property
    def eof(self) -> bool:
        with self._lock:
            return self._eof

    def _append_tail_text_locked(self, piece: str) -> None:
        if not piece:
            return
        combined = self._tail_text + piece
        if len(combined) > _TAIL_TEXT_MAX_CHARS:
            combined = combined[-_TAIL_TEXT_MAX_CHARS:]
        self._tail_text = combined

    def append(self, data: bytes) -> int:
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("data must be bytes")
        if not data:
            return self.total_bytes
        raw = bytes(data)
        with self._cond:
            self._append_tail_text_locked(self._tail_decoder.decode(raw, final=False))
            self._total_bytes += len(raw)

            if len(raw) >= self.capacity_bytes:
                kept = raw[-self.capacity_bytes :]
                self._chunks.clear()
                self._chunks.append(kept)
                self._buffered_bytes = len(kept)
            else:
                self._chunks.append(raw)
                self._buffered_bytes += len(raw)
                excess = self._buffered_bytes - self.capacity_bytes
                while excess > 0 and self._chunks:
                    head = self._chunks[0]
                    if len(head) <= excess:
                        self._chunks.popleft()
                        self._buffered_bytes -= len(head)
                        excess -= len(head)
                    else:
                        self._chunks[0] = head[excess:]
                        self._buffered_bytes -= excess
                        excess = 0

            self._base_offset = self._total_bytes - self._buffered_bytes
            self._cond.notify_all()
            return self._total_bytes

    def mark_eof(self) -> None:
        with self._cond:
            if not self._eof:
                self._append_tail_text_locked(self._tail_decoder.decode(b"", final=True))
                self._eof = True
            self._cond.notify_all()

    def wait_for_data(self, cursor: int, timeout: float) -> bool:
        if cursor < 0:
            raise ValueError("cursor must be >= 0")
        deadline = None if timeout <= 0 else (time.monotonic() + timeout)
        with self._cond:
            while self._total_bytes <= cursor and not self._eof:
                if deadline is None:
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return self._total_bytes > cursor or self._eof

    def _slice_locked(self, start_offset: int, max_bytes: int) -> bytes:
        """Copy up to max_bytes starting at start_offset >= _base_offset."""
        skip = start_offset - self._base_offset
        if skip < 0:
            skip = 0
        need = max_bytes
        parts: list[bytes] = []
        for chunk in self._chunks:
            clen = len(chunk)
            if skip >= clen:
                skip -= clen
                continue
            available = chunk[skip:]
            skip = 0
            if len(available) >= need:
                parts.append(available[:need])
                need = 0
                break
            parts.append(available)
            need -= len(available)
        return b"".join(parts)

    def read_text(
        self,
        cursor: int = 0,
        max_bytes: int = DEFAULT_READ_MAX_BYTES,
    ) -> dict[str, Any]:
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise ValueError("cursor must be a non-negative int")
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes < 1
            or max_bytes > MAX_RING_BYTES
        ):
            raise ValueError(f"max_bytes must be between 1 and {MAX_RING_BYTES}")

        with self._lock:
            requested_cursor = cursor
            effective_cursor = cursor
            truncated = False

            if effective_cursor < self._base_offset:
                effective_cursor = self._base_offset
                truncated = True
            elif effective_cursor > self._total_bytes:
                effective_cursor = self._total_bytes

            if effective_cursor >= self._total_bytes:
                return {
                    "cursor": effective_cursor,
                    "requested_cursor": requested_cursor,
                    "next_cursor": self._total_bytes if truncated else effective_cursor,
                    "text": "",
                    "bytes_read": 0,
                    "total_bytes": self._total_bytes,
                    "buffered_bytes": self._buffered_bytes,
                    "base_offset": self._base_offset,
                    "dropped_bytes": max(0, self._base_offset - requested_cursor),
                    "truncated": truncated,
                    "has_more": False,
                    "eof": self._eof,
                }

            if truncated:
                # Probe leading bytes so wraparound eviction never lands mid-codepoint.
                probe = self._slice_locked(effective_cursor, 4)
                _, skipped = skip_leading_utf8_continuations(probe)
                effective_cursor += skipped

            if effective_cursor >= self._total_bytes:
                dropped = max(0, effective_cursor - requested_cursor)
                return {
                    "cursor": effective_cursor,
                    "requested_cursor": requested_cursor,
                    "next_cursor": effective_cursor,
                    "text": "",
                    "bytes_read": 0,
                    "total_bytes": self._total_bytes,
                    "buffered_bytes": self._buffered_bytes,
                    "base_offset": self._base_offset,
                    "dropped_bytes": dropped,
                    "truncated": truncated,
                    "has_more": False,
                    "eof": self._eof,
                }

            raw = self._slice_locked(effective_cursor, max_bytes)
            at_eof = self._eof and (effective_cursor + len(raw) >= self._total_bytes)
            complete_bytes, _ = split_complete_utf8(raw, final=at_eof)
            if (
                not complete_bytes
                and raw
                and effective_cursor + len(raw) < self._total_bytes
            ):
                # Guarantee forward progress for tiny max_bytes (1..3) by emitting
                # the first complete UTF-8 codepoint (up to 4 bytes) when buffered.
                probe_raw = self._slice_locked(effective_cursor, 4)
                probe_eof = self._eof and (
                    effective_cursor + len(probe_raw) >= self._total_bytes
                )
                probe_complete, _ = split_complete_utf8(probe_raw, final=probe_eof)
                if probe_complete:
                    first_char = probe_complete.decode("utf-8", errors="replace")[0]
                    if first_char != "\ufffd":
                        complete_bytes = first_char.encode("utf-8")
                    elif probe_complete.startswith(b"\xef\xbf\xbd"):
                        complete_bytes = b"\xef\xbf\xbd"
                    else:
                        complete_bytes = probe_complete[:1]
            if not complete_bytes and raw and self._eof and effective_cursor + len(raw) >= self._total_bytes:
                complete_bytes = raw

            text = complete_bytes.decode("utf-8", errors="replace")
            next_cursor = effective_cursor + len(complete_bytes)
            dropped_bytes = max(0, effective_cursor - requested_cursor)
            has_more = next_cursor < self._total_bytes

            return {
                "cursor": effective_cursor,
                "requested_cursor": requested_cursor,
                "next_cursor": next_cursor,
                "text": text,
                "bytes_read": len(complete_bytes),
                "total_bytes": self._total_bytes,
                "buffered_bytes": self._buffered_bytes,
                "base_offset": self._base_offset,
                "dropped_bytes": dropped_bytes,
                "truncated": truncated,
                "has_more": has_more,
                "eof": self._eof,
            }

    def tail_text(self) -> str:
        with self._lock:
            return self._tail_text

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "capacity_bytes": self.capacity_bytes,
                "total_bytes": self._total_bytes,
                "buffered_bytes": self._buffered_bytes,
                "base_offset": self._base_offset,
                "eof": self._eof,
            }


def strip_ansi(text: str) -> str:
    """Strip VT/ANSI OSC, CSI, 2-byte ESC sequences, and BEL characters."""
    if not text:
        return ""
    cleaned = _OSC_RE.sub("", text)
    cleaned = _CSI_RE.sub("", cleaned)
    cleaned = _ESC_2BYTE_RE.sub("", cleaned)
    cleaned = _BEL_RE.sub("", cleaned)
    return cleaned


def detect_repl_prompt(
    text: str,
    *,
    custom_pattern: str | None = None,
) -> dict[str, Any]:
    """Detect whether the trailing active output line ends with a known REPL prompt."""
    cleaned = strip_ansi(text)
    trailing_line = cleaned.rsplit("\n", 1)[-1].rsplit("\r", 1)[-1]
    stripped_right = trailing_line.rstrip(" \t")

    if custom_pattern is not None:
        pat = re.compile(custom_pattern)
        if pat.search(trailing_line) or (stripped_right and pat.search(stripped_right)):
            return {
                "detected": True,
                "kind": "custom",
                "matched_line": trailing_line,
                "prompt_text": stripped_right,
            }

    if trailing_line:
        for kind, regex in _PROMPT_PATTERNS:
            if regex.match(trailing_line):
                return {
                    "detected": True,
                    "kind": kind,
                    "matched_line": trailing_line,
                    "prompt_text": stripped_right,
                }

    return {
        "detected": False,
        "kind": None,
        "matched_line": trailing_line,
        "prompt_text": "",
    }
