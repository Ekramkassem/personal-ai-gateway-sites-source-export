"""Windows-aware filesystem primitives for GNE.

Package import-light: stdlib only at import time, no gateway_v* or FastMCP imports.
Owner local-authority profile imposes no artificial path jail.
"""

from __future__ import annotations

import codecs
import errno
import fnmatch
import hashlib
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

T = TypeVar("T")

DEFAULT_MAX_BYTES = 1048576  # 1 MiB
DEFAULT_LENGTH = 2000
DEFAULT_CHUNK_SIZE = 65536
DEFAULT_MAX_LIST_ENTRIES = 1000
DEFAULT_RETRY_ATTEMPTS = 6
DEFAULT_RETRY_BASE_DELAY = 0.02
DEFAULT_RETRY_MAX_DELAY = 0.25

# Windows file attribute flags (beyond what stdlib `stat` always exposes)
FILE_ATTRIBUTE_READONLY = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x00000001)
FILE_ATTRIBUTE_HIDDEN = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x00000002)
FILE_ATTRIBUTE_SYSTEM = getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 0x00000004)
FILE_ATTRIBUTE_DIRECTORY = getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x00000010)
FILE_ATTRIBUTE_ARCHIVE = getattr(stat, "FILE_ATTRIBUTE_ARCHIVE", 0x00000020)
FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x00000400)
FILE_ATTRIBUTE_OFFLINE = getattr(stat, "FILE_ATTRIBUTE_OFFLINE", 0x00001000)
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
FILE_ATTRIBUTE_PINNED = 0x00080000
FILE_ATTRIBUTE_UNPINNED = 0x00100000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000

# Windows reparse point tags
IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
IO_REPARSE_TAG_LX_SYMLINK = 0xA000001D
IO_REPARSE_TAG_APPEXECLINK = getattr(stat, "IO_REPARSE_TAG_APPEXECLINK", 0x8000001B)
IO_REPARSE_TAG_ONEDRIVE = 0x80000021
IO_REPARSE_TAG_STORAGE_SYNC = 0x8000001E
IO_REPARSE_TAG_STORAGE_SYNC_FOLDER = 0x90000027
IO_REPARSE_TAG_PROJFS = 0x9000001C
IO_REPARSE_TAG_CLOUD = 0x9000001A
IO_REPARSE_TAG_CLOUD_MASK = 0xFFFF0FFF  # Cloud tags 0x9000001A .. 0x9000F01A

TRANSIENT_WINERRORS = frozenset((5, 32))

BOM_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"\xff\xfe\x00\x00", "utf-32-le", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be", "utf-32-be"),
    (b"\xef\xbb\xbf", "utf-8-bom", "utf-8"),
    (b"\xff\xfe", "utf-16-le", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be", "utf-16-be"),
)


class OfflineHydrationError(OSError):
    """Raised when reading an offline cloud placeholder is disallowed by caller."""


def normalize_path(path: str | os.PathLike[str]) -> str:
    """Return an absolute normalized path without resolving symlinks/reparse points."""
    raw = os.fspath(path)
    if os.name == "nt":
        if raw.startswith("\\\\?\\UNC\\"):
            raw = "\\\\" + raw[8:]
        elif raw.startswith("\\\\?\\"):
            raw = raw[4:]
    return os.path.normpath(os.path.abspath(raw))


def to_win_long_path(path: str | os.PathLike[str], *, force: bool = False) -> str:
    """Convert path to Windows extended-length \\\\?\\ form when needed."""
    raw = os.fspath(path)
    if os.name != "nt":
        return os.path.abspath(raw)
    if raw.startswith("\\\\?\\") or raw.startswith("\\\\.\\"):
        return raw
    norm = os.path.normpath(os.path.abspath(raw))
    if not force and len(norm) < 240:
        return norm
    if norm.startswith("\\\\"):
        return "\\\\?\\UNC\\" + norm[2:]
    return "\\\\?\\" + norm


def display_path(path: str | os.PathLike[str]) -> str:
    """Strip \\\\?\\ prefix for clean human/JSON display."""
    raw = os.fspath(path)
    if os.name == "nt":
        if raw.startswith("\\\\?\\UNC\\"):
            return "\\\\" + raw[8:]
        if raw.startswith("\\\\?\\"):
            return raw[4:]
    return raw


def _os_path(path: str | os.PathLike[str]) -> str:
    """Internal OS-call path helper: uses \\\\?\\ automatically for long Windows paths."""
    return to_win_long_path(path, force=(os.name == "nt" and len(os.path.abspath(os.fspath(path))) >= 240))


def is_transient_winerror(exc: BaseException) -> bool:
    """Return True for transient Windows ERROR_ACCESS_DENIED (5) / SHARING_VIOLATION (32)."""
    winerr = getattr(exc, "winerror", None)
    if winerr in TRANSIENT_WINERRORS:
        return True
    if os.name == "nt" and isinstance(exc, PermissionError) and winerr is None:
        return getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM)
    return False


def retry_win32_transient(
    fn: Callable[[], T],
    *,
    max_attempts: int = DEFAULT_RETRY_ATTEMPTS,
    base_delay: float = DEFAULT_RETRY_BASE_DELAY,
    max_delay: float = DEFAULT_RETRY_MAX_DELAY,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Retry an operation on transient WinError 5 / 32 with bounded exponential backoff."""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            return fn()
        except OSError as exc:
            if attempt + 1 >= attempts or not is_transient_winerror(exc):
                raise
            delay = min(max_delay, base_delay * (2**attempt))
            sleep_fn(delay)
    raise AssertionError("unreachable")


def is_cloud_reparse_tag(tag: int) -> bool:
    """Return True if the Windows reparse tag identifies a cloud/OneDrive placeholder."""
    if not tag:
        return False
    if (tag & IO_REPARSE_TAG_CLOUD_MASK) == IO_REPARSE_TAG_CLOUD:
        return True
    return tag in (
        IO_REPARSE_TAG_ONEDRIVE,
        IO_REPARSE_TAG_STORAGE_SYNC,
        IO_REPARSE_TAG_STORAGE_SYNC_FOLDER,
        IO_REPARSE_TAG_PROJFS,
    )


def classify_reparse_point(file_attributes: int, reparse_tag: int) -> dict[str, Any]:
    """Classify Windows file attributes and reparse tags without touching file data."""
    is_reparse = bool(file_attributes & FILE_ATTRIBUTE_REPARSE_POINT) or bool(reparse_tag)
    is_cloud = is_cloud_reparse_tag(reparse_tag)
    is_symlink = reparse_tag == IO_REPARSE_TAG_SYMLINK
    is_junction = reparse_tag == IO_REPARSE_TAG_MOUNT_POINT
    is_wsl_symlink = reparse_tag == IO_REPARSE_TAG_LX_SYMLINK
    is_appexeclink = reparse_tag == IO_REPARSE_TAG_APPEXECLINK

    if is_symlink:
        kind = "symlink"
    elif is_junction:
        kind = "junction"
    elif is_wsl_symlink:
        kind = "wsl_symlink"
    elif is_cloud:
        kind = "cloud"
    elif is_appexeclink:
        kind = "appexeclink"
    elif is_reparse:
        kind = "other_reparse"
    else:
        kind = "none"

    offline_attr = bool(file_attributes & FILE_ATTRIBUTE_OFFLINE)
    recall_open = bool(file_attributes & FILE_ATTRIBUTE_RECALL_ON_OPEN)
    recall_data = bool(file_attributes & FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS)
    pinned = bool(file_attributes & FILE_ATTRIBUTE_PINNED)
    unpinned = bool(file_attributes & FILE_ATTRIBUTE_UNPINNED)

    offline_hydration_required = offline_attr or recall_open or recall_data
    return {
        "is_reparse_point": is_reparse,
        "kind": kind,
        "reparse_tag": int(reparse_tag),
        "reparse_tag_hex": hex(reparse_tag) if reparse_tag else "0x0",
        "is_symlink_or_junction": is_symlink or is_junction or is_wsl_symlink,
        "is_cloud_placeholder": is_cloud,
        "offline_hydration_required": offline_hydration_required,
        "is_pinned": pinned,
        "is_unpinned": unpinned,
        "attributes": {
            "readonly": bool(file_attributes & FILE_ATTRIBUTE_READONLY),
            "hidden": bool(file_attributes & FILE_ATTRIBUTE_HIDDEN),
            "system": bool(file_attributes & FILE_ATTRIBUTE_SYSTEM),
            "directory": bool(file_attributes & FILE_ATTRIBUTE_DIRECTORY),
            "offline": offline_attr,
            "recall_on_open": recall_open,
            "recall_on_data_access": recall_data,
        },
    }


def _stat_to_info(path_str: str, st: os.stat_result) -> dict[str, Any]:
    """Convert os.stat_result (from lstat) into a JSON-serializable metadata dict."""
    attrs = getattr(st, "st_file_attributes", 0) or 0
    tag = getattr(st, "st_reparse_tag", 0) or 0
    reparse = classify_reparse_point(attrs, tag)
    mode = st.st_mode

    if stat.S_ISLNK(mode) or reparse["kind"] in ("symlink", "wsl_symlink"):
        kind = "symlink"
    elif reparse["kind"] == "junction":
        kind = "junction"
    elif stat.S_ISDIR(mode) or bool(attrs & FILE_ATTRIBUTE_DIRECTORY):
        kind = "cloud_dir" if reparse["is_cloud_placeholder"] else "directory"
    elif stat.S_ISREG(mode):
        kind = "cloud_file" if reparse["is_cloud_placeholder"] else "file"
    else:
        kind = "other"

    symlink_target: str | None = None
    if reparse["kind"] in ("symlink", "junction") or stat.S_ISLNK(mode):
        try:
            symlink_target = os.readlink(_os_path(path_str))
        except OSError:
            symlink_target = None

    birthtime_ns = getattr(st, "st_birthtime_ns", None)
    if birthtime_ns is None:
        birthtime = getattr(st, "st_birthtime", None)
        birthtime_ns = int(birthtime * 1_000_000_000) if birthtime is not None else None

    return {
        "ok": True,
        "exists": True,
        "path": display_path(path_str),
        "kind": kind,
        "is_file": kind in ("file", "cloud_file"),
        "is_dir": kind in ("directory", "cloud_dir"),
        "is_symlink": kind in ("symlink", "junction"),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
        "atime_ns": st.st_atime_ns,
        "birthtime_ns": birthtime_ns,
        "dev": st.st_dev,
        "ino": st.st_ino,
        "nlink": st.st_nlink,
        "file_attributes": attrs,
        "reparse": reparse,
        "offline_hydration_required": reparse["offline_hydration_required"],
        "symlink_target": symlink_target,
    }


def get_file_info(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Stat a path via os.lstat without following symlinks or hydrating cloud files."""
    norm = normalize_path(path)
    try:
        st = retry_win32_transient(lambda: os.lstat(_os_path(norm)))
    except FileNotFoundError:
        return {
            "ok": False,
            "exists": False,
            "path": norm,
            "error": "not_found",
        }
    except OSError as exc:
        return {
            "ok": False,
            "exists": False,
            "path": norm,
            "error": type(exc).__name__,
            "message": str(exc),
            "winerror": getattr(exc, "winerror", None),
        }
    info = _stat_to_info(norm, st)
    if info["is_symlink"]:
        try:
            target_st = os.stat(_os_path(norm))
            info["target_exists"] = True
            info["target_size"] = target_st.st_size
            info["target_is_dir"] = stat.S_ISDIR(target_st.st_mode)
        except OSError as exc:
            info["target_exists"] = False
            info["target_error"] = str(exc)
    return info


stat_path = get_file_info


def detect_bom(raw_prefix: bytes) -> tuple[bytes, str | None, str | None]:
    """Detect BOM signature from leading bytes -> (bom_bytes, bom_name, encoding)."""
    for sig, bom_name, enc in BOM_SIGNATURES:
        if raw_prefix.startswith(sig):
            return sig, bom_name, enc
    return b"", None, None


def detect_newline_style(text: str) -> str:
    """Detect dominant line-ending style: 'crlf', 'lf', 'cr', 'mixed', or 'none'."""
    crlf = text.count("\r\n")
    stripped = text.replace("\r\n", "")
    lf = stripped.count("\n")
    cr = stripped.count("\r")
    total = crlf + lf + cr
    if total == 0:
        return "none"
    kinds = sum(1 for c in (crlf, lf, cr) if c > 0)
    if kinds > 1:
        return "mixed"
    if crlf > 0:
        return "crlf"
    if lf > 0:
        return "lf"
    return "cr"


def dominant_newline_str(style: str, default: str = "\n") -> str:
    """Map newline style label to concrete line separator."""
    if style == "crlf":
        return "\r\n"
    if style == "lf":
        return "\n"
    if style == "cr":
        return "\r"
    return default


def normalize_text_newlines(text: str, target_newline: str) -> str:
    """Normalize any CRLF/CR/LF line endings in text to `target_newline`."""
    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    if target_newline == "\n":
        return unified
    return unified.replace("\n", target_newline)


def detect_text_format(raw: bytes, requested_encoding: str = "utf-8") -> dict[str, Any]:
    """Inspect BOM, encoding, and newline style from raw bytes."""
    bom_bytes, bom_name, bom_encoding = detect_bom(raw[:4])
    effective_encoding = bom_encoding or requested_encoding or "utf-8"
    payload = raw[len(bom_bytes) :]
    try:
        text = payload.decode(effective_encoding, errors="strict")
        decode_errors = False
    except UnicodeDecodeError:
        text = payload.decode(effective_encoding, errors="replace")
        decode_errors = True
    newline_style = detect_newline_style(text)
    return {
        "bom_bytes": bom_bytes,
        "bom": bom_name,
        "encoding": effective_encoding,
        "newline": newline_style,
        "decode_errors": decode_errors,
    }


def _inspect_existing_format(path_str: str, requested_encoding: str, sample_bytes: int = 65536) -> dict[str, Any] | None:
    """Read a bounded prefix of an existing file to preserve BOM and CRLF/LF."""
    os_p = _os_path(path_str)
    try:
        with retry_win32_transient(lambda: open(os_p, "rb")) as fh:
            sample = fh.read(sample_bytes)
    except FileNotFoundError:
        return None
    return detect_text_format(sample, requested_encoding=requested_encoding)


def _newline_needle_for_encoding(encoding: str) -> tuple[bytes, int]:
    """Return (newline_bytes, unit_alignment) for reverse-seek scanning."""
    canon = codecs.lookup(encoding).name
    if canon == "utf-16-le":
        return b"\n\x00", 2
    if canon == "utf-16-be":
        return b"\x00\n", 2
    if canon == "utf-32-le":
        return b"\n\x00\x00\x00", 4
    if canon == "utf-32-be":
        return b"\x00\x00\x00\n", 4
    return b"\n", 1


def _find_aligned_newlines(buf: bytes, nl_bytes: bytes, align: int, base_offset: int, bom_len: int) -> list[int]:
    """Find byte positions of newline tokens aligned relative to bom_len."""
    if align == 1:
        positions: list[int] = []
        idx = buf.find(nl_bytes)
        while idx != -1:
            positions.append(base_offset + idx)
            idx = buf.find(nl_bytes, idx + 1)
        return positions

    positions = []
    start = 0
    while True:
        idx = buf.find(nl_bytes, start)
        if idx == -1:
            break
        abs_idx = base_offset + idx
        if (abs_idx - bom_len) % align == 0:
            positions.append(abs_idx)
            start = idx + align
        else:
            start = idx + 1
    return positions


def _reverse_seek_tail_start(
    fh: Any,
    file_size: int,
    bom_len: int,
    tail_lines: int,
    max_bytes: int,
    nl_bytes: bytes,
    align: int,
) -> tuple[int, bool]:
    """Seek backwards from EOF in chunks to locate start byte offset for `tail_lines`."""
    if file_size <= bom_len or tail_lines <= 0:
        return bom_len, False

    nl_len = len(nl_bytes)
    if file_size - bom_len >= nl_len:
        fh.seek(file_size - nl_len)
        ends_with_nl = fh.read(nl_len) == nl_bytes
    else:
        ends_with_nl = False

    scan_limit = max(max_bytes, 65536)
    min_pos = max(bom_len, file_size - scan_limit)
    cursor = file_size - nl_len if ends_with_nl else file_size

    newline_offsets: list[int] = []
    # Keep overlap of nl_len - 1 so multi-byte newlines spanning chunks aren't missed
    overlap = nl_len - 1
    pos = cursor
    while pos > min_pos and len(newline_offsets) < tail_lines:
        chunk_start = max(min_pos, pos - DEFAULT_CHUNK_SIZE)
        read_end = min(cursor, pos + overlap)
        fh.seek(chunk_start)
        buf = fh.read(read_end - chunk_start)
        found = _find_aligned_newlines(buf, nl_bytes, align, chunk_start, bom_len)
        # Only count newlines strictly before pos (plus those in newly scanned range)
        found = [p for p in found if chunk_start <= p < pos]
        if found:
            # prepend in reverse collection or extend reversed
            newline_offsets = found + newline_offsets
            if len(newline_offsets) >= tail_lines:
                target_nl = newline_offsets[-tail_lines]
                return target_nl + nl_len, False
        pos = chunk_start

    if min_pos > bom_len:
        return min_pos, True
    return bom_len, False


def _looks_binary(sample: bytes, encoding: str) -> bool:
    """Heuristic binary check that avoids false positives on UTF-16/UTF-32 text."""
    canon = codecs.lookup(encoding).name
    if canon.startswith("utf-16") or canon.startswith("utf-32"):
        return False
    return b"\x00" in sample[:8192]


def read_file(
    path: str | os.PathLike[str],
    offset: int = 0,
    length: int = DEFAULT_LENGTH,
    max_bytes: int = DEFAULT_MAX_BYTES,
    encoding: str = "utf-8",
    *,
    reject_offline: bool = False,
    byte_offset: int | None = None,
    errors: str = "replace",
) -> dict[str, Any]:
    """Read a bounded slice of a file with forward or reverse-seek negative-offset tail.

    Supports BOM detection, CRLF/LF reporting, Windows long paths, transient WinError 5/32
    retries, and reparse-tag-aware offline hydration inspection.
    """
    if length < 0:
        raise ValueError("length must be >= 0")
    if max_bytes <= 0:
        raise ValueError("max_bytes must be > 0")

    norm = normalize_path(path)
    os_p = _os_path(norm)
    info = get_file_info(norm)
    if not info.get("exists"):
        return {
            "ok": False,
            "path": norm,
            "error": info.get("error", "not_found"),
            "message": info.get("message", f"Path does not exist: {norm}"),
        }
    if info["is_dir"]:
        return {
            "ok": False,
            "path": norm,
            "error": "is_directory",
            "message": f"Cannot read directory as file: {norm}",
        }
    if reject_offline and info.get("offline_hydration_required"):
        raise OfflineHydrationError(f"Offline cloud file requires hydration: {norm}")

    def _open_rb() -> Any:
        return open(os_p, "rb")

    with retry_win32_transient(_open_rb) as fh:
        file_size = fh.seek(0, os.SEEK_END)
        fh.seek(0)
        head4 = fh.read(4)
        bom_bytes, bom_name, bom_encoding = detect_bom(head4)
        bom_len = len(bom_bytes)
        effective_encoding = bom_encoding or encoding or "utf-8"
        nl_bytes, align = _newline_needle_for_encoding(effective_encoding)

        if byte_offset is not None:
            start_byte = max(bom_len, file_size + byte_offset) if byte_offset < 0 else min(file_size, max(bom_len, byte_offset))
            fh.seek(start_byte)
            raw_slice = fh.read(max_bytes)
            end_byte = start_byte + len(raw_slice)
            truncated = end_byte < file_size
            reverse_seek_used = byte_offset < 0
            start_line = None
        elif offset < 0:
            tail_count = abs(offset)
            start_byte, seek_truncated = _reverse_seek_tail_start(
                fh, file_size, bom_len, tail_count, max_bytes, nl_bytes, align
            )
            fh.seek(start_byte)
            raw_slice = fh.read(max_bytes)
            end_byte = start_byte + len(raw_slice)
            truncated = seek_truncated or (end_byte < file_size)
            reverse_seek_used = True
            start_line = None
        else:
            reverse_seek_used = False
            # Stream forward from after BOM without slurping arbitrary files
            fh.seek(bom_len)
            start_byte = bom_len
            skipped_lines = 0
            # Cap pre-offset scanning so huge offsets can't hang on multi-GB files
            max_skip_bytes = max(max_bytes * 16, 16 * 1024 * 1024)
            scanned = 0
            leftover = b""
            while skipped_lines < offset:
                if scanned >= max_skip_bytes:
                    return {
                        "ok": False,
                        "path": norm,
                        "error": "offset_scan_limit_exceeded",
                        "message": f"Skipped past scan limit ({max_skip_bytes} bytes) before reaching line {offset}",
                        "total_bytes": file_size,
                    }
                chunk = fh.read(min(DEFAULT_CHUNK_SIZE, max_skip_bytes - scanned))
                if not chunk:
                    start_byte = file_size
                    break
                scanned += len(chunk)
                buf = leftover + chunk
                nls = _find_aligned_newlines(buf, nl_bytes, align, 0, 0)
                if skipped_lines + len(nls) >= offset:
                    need_idx = offset - skipped_lines - 1
                    nl_pos_in_buf = nls[need_idx]
                    after_nl_in_buf = nl_pos_in_buf + len(nl_bytes)
                    start_byte = bom_len + scanned - len(buf) + after_nl_in_buf
                    fh.seek(start_byte)
                    skipped_lines = offset
                    break
                skipped_lines += len(nls)
                keep = len(nl_bytes) - 1
                leftover = buf[-keep:] if keep > 0 else b""
            raw_slice = fh.read(max_bytes + 1)
            if len(raw_slice) > max_bytes:
                raw_slice = raw_slice[:max_bytes]
                truncated = True
            else:
                truncated = (start_byte + len(raw_slice)) < file_size
            end_byte = start_byte + len(raw_slice)
            start_line = offset

    is_binary = _looks_binary(raw_slice, effective_encoding)
    if is_binary:
        return {
            "ok": True,
            "path": norm,
            "binary": True,
            "size": file_size,
            "total_bytes": file_size,
            "bytes_read": len(raw_slice),
            "start_byte": start_byte,
            "end_byte": end_byte,
            "truncated": truncated,
            "reverse_seek": reverse_seek_used,
            "encoding": None,
            "bom": bom_name,
            "newline": "binary",
            "content": None,
            "content_hex_preview": raw_slice[:256].hex(),
            "sha256_slice": hashlib.sha256(raw_slice).hexdigest(),
            "offline_hydration": info.get("offline_hydration_required", False),
            "reparse": info.get("reparse"),
        }

    text = raw_slice.decode(effective_encoding, errors=errors)
    newline_style = detect_newline_style(text)

    lines_returned: int | None = None
    if byte_offset is None and length >= 0:
        lines = text.splitlines(keepends=True)
        if len(lines) > length:
            lines = lines[:length]
            text = "".join(lines)
            truncated = True
        lines_returned = len(lines)
    else:
        lines_returned = len(text.splitlines()) if text else 0

    return {
        "ok": True,
        "path": norm,
        "binary": False,
        "content": text,
        "size": file_size,
        "total_bytes": file_size,
        "bytes_read": len(raw_slice),
        "start_byte": start_byte,
        "end_byte": end_byte,
        "offset": offset,
        "start_line": start_line,
        "lines_returned": lines_returned,
        "truncated": truncated,
        "reverse_seek": reverse_seek_used,
        "encoding": effective_encoding,
        "bom": bom_name,
        "newline": newline_style,
        "sha256_slice": hashlib.sha256(raw_slice).hexdigest(),
        "offline_hydration": info.get("offline_hydration_required", False),
        "reparse": info.get("reparse"),
    }


def read_multiple_files(
    paths: Iterable[str | os.PathLike[str] | dict[str, Any]],
    max_bytes_each: int = DEFAULT_MAX_BYTES,
    encoding: str = "utf-8",
    *,
    total_max_bytes: int | None = None,
    reject_offline: bool = False,
) -> dict[str, Any]:
    """Read multiple files with per-file and optional aggregate byte budgets."""
    if max_bytes_each <= 0:
        raise ValueError("max_bytes_each must be > 0")
    items = list(paths)
    if total_max_bytes is None:
        total_max_bytes = max(max_bytes_each * max(1, len(items)), max_bytes_each)

    results: list[dict[str, Any]] = []
    bytes_used = 0
    budget_exhausted = False
    succeeded = 0
    failed = 0

    for item in items:
        if isinstance(item, dict):
            p = item["path"]
            offset = int(item.get("offset", 0))
            length = int(item.get("length", DEFAULT_LENGTH))
            item_max = int(item.get("max_bytes", max_bytes_each))
            item_enc = str(item.get("encoding", encoding))
            item_byte_offset = item.get("byte_offset")
        else:
            p = item
            offset = 0
            length = DEFAULT_LENGTH
            item_max = max_bytes_each
            item_enc = encoding
            item_byte_offset = None

        remaining = total_max_bytes - bytes_used
        if remaining <= 0:
            budget_exhausted = True
            failed += 1
            results.append(
                {
                    "ok": False,
                    "path": normalize_path(p),
                    "error": "total_byte_budget_exhausted",
                    "message": f"Aggregate read budget ({total_max_bytes} bytes) exhausted",
                }
            )
            continue

        cap = min(item_max, remaining)
        try:
            res = read_file(
                p,
                offset=offset,
                length=length,
                max_bytes=cap,
                encoding=item_enc,
                reject_offline=reject_offline,
                byte_offset=item_byte_offset,
            )
        except Exception as exc:
            res = {
                "ok": False,
                "path": normalize_path(p),
                "error": type(exc).__name__,
                "message": str(exc),
            }

        results.append(res)
        if res.get("ok"):
            succeeded += 1
            bytes_used += int(res.get("bytes_read", 0))
        else:
            failed += 1

    return {
        "ok": failed == 0,
        "count": len(results),
        "succeeded": succeeded,
        "failed": failed,
        "total_bytes_read": bytes_used,
        "total_max_bytes": total_max_bytes,
        "budget_exhausted": budget_exhausted,
        "files": results,
    }


def list_directory(
    path: str | os.PathLike[str],
    *,
    recursive: bool = False,
    max_depth: int | None = None,
    max_entries: int = DEFAULT_MAX_LIST_ENTRIES,
    include_hidden: bool = True,
    follow_symlinks: bool = False,
    pattern: str | None = None,
) -> dict[str, Any]:
    """List directory entries with reparse-tag awareness and symlink loop protection."""
    if max_entries <= 0:
        raise ValueError("max_entries must be > 0")
    norm = normalize_path(path)
    root_info = get_file_info(norm)
    if not root_info.get("exists"):
        return {
            "ok": False,
            "path": norm,
            "error": root_info.get("error", "not_found"),
            "entries": [],
        }
    if not root_info.get("is_dir"):
        return {
            "ok": False,
            "path": norm,
            "error": "not_a_directory",
            "entries": [],
        }

    entries: list[dict[str, Any]] = []
    truncated = False
    loops_detected = 0
    visited_dirs: set[tuple[int, int]] = set()
    root_dev = root_info.get("dev") or 0
    root_ino = root_info.get("ino") or 0
    if root_ino:
        visited_dirs.add((root_dev, root_ino))

    def _walk(dir_path: str, depth: int) -> None:
        nonlocal truncated, loops_detected
        if truncated:
            return
        try:
            scandir_iter = retry_win32_transient(lambda: os.scandir(_os_path(dir_path)))
        except OSError as exc:
            entries.append(
                {
                    "name": os.path.basename(dir_path) or dir_path,
                    "path": dir_path,
                    "kind": "error",
                    "error": type(exc).__name__,
                    "message": str(exc),
                    "depth": depth,
                }
            )
            return

        with scandir_iter as it:
            items = sorted(it, key=lambda e: e.name.lower())

        for entry in items:
            if len(entries) >= max_entries:
                truncated = True
                return
            entry_norm = os.path.join(dir_path, entry.name)
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                entries.append(
                    {
                        "name": entry.name,
                        "path": entry_norm,
                        "kind": "error",
                        "error": type(exc).__name__,
                        "message": str(exc),
                        "depth": depth,
                    }
                )
                continue

            info = _stat_to_info(entry_norm, st)
            if not include_hidden and info["reparse"]["attributes"]["hidden"]:
                continue

            is_link_dir = info["is_symlink"] and (
                info["reparse"]["kind"] == "junction"
                or bool(info["file_attributes"] & FILE_ATTRIBUTE_DIRECTORY)
                or entry.is_dir(follow_symlinks=True)
            )

            loop_detected = False
            should_recurse = False
            if recursive and (max_depth is None or depth < max_depth):
                if info["is_dir"] and not info["is_symlink"]:
                    # Cloud directories (OneDrive, etc.) are traversed normally unless cyclic
                    dev_ino = (info["dev"], info["ino"])
                    if info["ino"] and dev_ino in visited_dirs:
                        loop_detected = True
                        loops_detected += 1
                    else:
                        if info["ino"]:
                            visited_dirs.add(dev_ino)
                        should_recurse = True
                elif is_link_dir and follow_symlinks:
                    try:
                        target_st = os.stat(_os_path(entry_norm))
                        dev_ino = (target_st.st_dev, target_st.st_ino)
                        if target_st.st_ino and dev_ino in visited_dirs:
                            loop_detected = True
                            loops_detected += 1
                        else:
                            if target_st.st_ino:
                                visited_dirs.add(dev_ino)
                            should_recurse = True
                    except OSError:
                        should_recurse = False

            include_entry = pattern is None or fnmatch.fnmatch(entry.name, pattern)
            if include_entry:
                record = {
                    "name": entry.name,
                    "path": entry_norm,
                    "kind": info["kind"],
                    "is_dir": info["is_dir"],
                    "is_file": info["is_file"],
                    "is_symlink": info["is_symlink"],
                    "size": info["size"],
                    "mtime_ns": info["mtime_ns"],
                    "offline_hydration_required": info["offline_hydration_required"],
                    "reparse_kind": info["reparse"]["kind"],
                    "reparse_tag_hex": info["reparse"]["reparse_tag_hex"],
                    "depth": depth,
                }
                if info["symlink_target"] is not None:
                    record["symlink_target"] = info["symlink_target"]
                if loop_detected:
                    record["loop_detected"] = True
                entries.append(record)

            if should_recurse and not truncated:
                _walk(entry_norm, depth + 1)

    _walk(norm, 0)
    return {
        "ok": True,
        "path": norm,
        "count": len(entries),
        "truncated": truncated,
        "loops_detected": loops_detected,
        "entries": entries,
    }


def file_sha256(path_str: str) -> str:
    """Compute SHA-256 hex digest using constant-memory streaming file_digest."""
    os_p = _os_path(path_str)
    with retry_win32_transient(lambda: open(os_p, "rb")) as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _file_sha256(path_str: str, *, max_bytes: int | None = None) -> tuple[str, bytes]:
    """Read raw file bytes (optionally bounded by max_bytes) and return (sha256, raw_bytes)."""
    os_p = _os_path(path_str)
    with retry_win32_transient(lambda: open(os_p, "rb")) as fh:
        if max_bytes is not None:
            data = fh.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError(f"File exceeds max_bytes ({max_bytes})")
        else:
            data = fh.read()
    return hashlib.sha256(data).hexdigest(), data


def atomic_write_bytes(
    path: str | os.PathLike[str],
    data: bytes,
    *,
    create_parents: bool = True,
) -> None:
    """Atomically write bytes via a same-directory temp file, fsync, and os.replace."""
    norm = normalize_path(path)
    parent = os.path.dirname(norm)
    if create_parents and parent:
        retry_win32_transient(lambda: os.makedirs(_os_path(parent), exist_ok=True))

    os_parent = _os_path(parent) if parent else "."
    os_target = _os_path(norm)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=os_parent,
            prefix=".gne-tmp-",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        retry_win32_transient(lambda: os.replace(tmp_path, os_target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                retry_win32_transient(lambda: os.unlink(tmp_path), max_attempts=3)
            except OSError:
                pass


def write_file(
    path: str | os.PathLike[str],
    content: str,
    encoding: str = "utf-8",
    expected_sha256: str | None = None,
    run_id: str | None = None,
    *,
    newline: str = "preserve",
    preserve_bom: bool = True,
    create_parents: bool = True,
    ledger: Any = None,
    record_ledger: bool = True,
    actor: str = "gne",
) -> dict[str, Any]:
    """Atomically write text to `path`, preserving existing BOM and CRLF/LF by default."""
    if not isinstance(content, str):
        raise TypeError("content must be a str")

    norm = normalize_path(path)
    before_sha256: str | None = None
    before_bytes: bytes | None = None
    before_meta: dict[str, Any] | None = None
    existed = False

    ledger_obj = None
    if record_ledger:
        if ledger is None:
            from . import ledger as _ledger

            ledger_obj = _ledger.get_default_ledger()
        else:
            ledger_obj = ledger

    if os.path.lexists(_os_path(norm)):
        existed = True
        st = retry_win32_transient(lambda: os.lstat(_os_path(norm)))
        if ledger_obj is not None and st.st_size > ledger_obj.max_blob_bytes:
            return {
                "ok": False,
                "applied": False,
                "path": norm,
                "error": "preimage_exceeds_ledger_limit",
                "size": st.st_size,
                "max_blob_bytes": ledger_obj.max_blob_bytes,
                "message": (
                    f"Existing file ({st.st_size} bytes) exceeds ledger max_blob_bytes "
                    f"({ledger_obj.max_blob_bytes}); refusing mutation without durable before-image"
                ),
            }
        read_cap = ledger_obj.max_blob_bytes if ledger_obj is not None else None
        before_sha256, before_bytes = _file_sha256(norm, max_bytes=read_cap)
        fmt = detect_text_format(before_bytes, requested_encoding=encoding)
        before_meta = {
            "encoding": fmt["encoding"],
            "bom": fmt["bom"],
            "newline": fmt["newline"],
            "size": len(before_bytes),
        }

    if expected_sha256 is not None:
        actual = before_sha256 or ""
        if actual != expected_sha256:
            return {
                "ok": False,
                "applied": False,
                "path": norm,
                "error": "sha256_mismatch",
                "expected_sha256": expected_sha256,
                "actual_sha256": before_sha256,
            }

    # Determine target encoding & BOM
    target_bom_bytes = b""
    target_bom_name: str | None = None
    target_encoding = encoding or "utf-8"

    if preserve_bom and existed:
        sample = before_bytes[:4] if before_bytes is not None else None
        if sample is None:
            with retry_win32_transient(lambda: open(_os_path(norm), "rb")) as fh:
                sample = fh.read(4)
        b_bytes, b_name, b_enc = detect_bom(sample)
        if b_bytes:
            target_bom_bytes = b_bytes
            target_bom_name = b_name
            if encoding == "utf-8" and b_enc:
                target_encoding = b_enc
    elif content.startswith("\ufeff") and target_encoding.lower().replace("_", "-") in ("utf-8", "utf-8-sig"):
        target_bom_bytes = b"\xef\xbb\xbf"
        target_bom_name = "utf-8-bom"

    # Strip leading U+FEFF if we explicitly write BOM bytes so we never double-encode BOM
    text_body = content[1:] if (target_bom_bytes and content.startswith("\ufeff")) else content

    # Determine target newline style
    if newline == "preserve":
        existing_nl = before_meta["newline"] if before_meta else "none"
        target_nl_style = existing_nl if existing_nl in ("crlf", "lf", "cr") else "lf"
    elif newline in ("crlf", "\r\n"):
        target_nl_style = "crlf"
    elif newline in ("lf", "\n"):
        target_nl_style = "lf"
    elif newline in ("cr", "\r"):
        target_nl_style = "cr"
    else:
        raise ValueError(f"Unsupported newline option: {newline!r}")

    if target_nl_style != "none":
        text_body = normalize_text_newlines(text_body, dominant_newline_str(target_nl_style))

    encoded_body = text_body.encode(target_encoding)
    out_bytes = target_bom_bytes + encoded_body
    after_sha256 = hashlib.sha256(out_bytes).hexdigest()

    after_meta = {
        "encoding": target_encoding,
        "bom": target_bom_name,
        "newline": target_nl_style,
        "size": len(out_bytes),
    }

    undo_id: str | None = None
    if ledger_obj is not None:
        undo_id = ledger_obj.prepare_mutation(
            op="write",
            path=norm,
            before_bytes=before_bytes,
            after_bytes=out_bytes,
            before_sha256=before_sha256,
            after_sha256=after_sha256,
            before_meta=before_meta,
            after_meta=after_meta,
            actor=actor,
            run_id=run_id,
            require_before_blob=existed,
        )

    try:
        atomic_write_bytes(norm, out_bytes, create_parents=create_parents)
    except BaseException as exc:
        if ledger_obj is not None and undo_id is not None:
            ledger_obj.abort_mutation(undo_id, error=f"{type(exc).__name__}: {exc}")
        raise

    if ledger_obj is not None and undo_id is not None:
        ledger_obj.finalize_mutation(
            undo_id,
            detail={
                "existed": existed,
                "encoding": target_encoding,
                "bom": target_bom_name,
                "newline": target_nl_style,
                "size": len(out_bytes),
            },
        )

    return {
        "ok": True,
        "applied": True,
        "path": norm,
        "existed": existed,
        "bytes_written": len(out_bytes),
        "before_sha256": before_sha256,
        "sha256": after_sha256,
        "encoding": target_encoding,
        "bom": target_bom_name,
        "newline": target_nl_style,
        "undo_id": undo_id,
        "run_id": run_id,
    }


def move_file(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    run_id: str | None = None,
    *,
    overwrite: bool = False,
    create_parents: bool = True,
    ledger: Any = None,
    record_ledger: bool = True,
    actor: str = "gne",
) -> dict[str, Any]:
    """Move a file or directory with long-path support and transient WinError 5/32 retries."""
    src_norm = normalize_path(source)
    dst_norm = normalize_path(destination)
    os_src = _os_path(src_norm)
    os_dst = _os_path(dst_norm)

    src_info = get_file_info(src_norm)
    if not src_info.get("exists"):
        return {
            "ok": False,
            "source": src_norm,
            "destination": dst_norm,
            "error": "source_not_found",
            "message": f"Source does not exist: {src_norm}",
        }

    if src_norm == dst_norm:
        return {
            "ok": True,
            "moved": False,
            "source": src_norm,
            "destination": dst_norm,
            "same_path": True,
        }

    dst_exists = os.path.lexists(os_dst)
    if dst_exists and not overwrite:
        return {
            "ok": False,
            "source": src_norm,
            "destination": dst_norm,
            "error": "destination_exists",
            "message": f"Destination already exists: {dst_norm}",
        }

    dst_parent = os.path.dirname(dst_norm)
    if create_parents and dst_parent:
        retry_win32_transient(lambda: os.makedirs(_os_path(dst_parent), exist_ok=True))

    src_sha256: str | None = None
    if src_info.get("is_file") and not src_info.get("offline_hydration_required"):
        try:
            src_sha256 = file_sha256(src_norm)
        except OSError:
            src_sha256 = None

    ledger_obj = None
    undo_id: str | None = None
    if record_ledger:
        if ledger is None:
            from . import ledger as _ledger

            ledger_obj = _ledger.get_default_ledger()
        else:
            ledger_obj = ledger
        undo_id = ledger_obj.prepare_mutation(
            op="move",
            path=src_norm,
            dst_path=dst_norm,
            before_bytes=None,
            after_bytes=None,
            before_sha256=src_sha256,
            after_sha256=src_sha256,
            before_meta={"kind": src_info.get("kind"), "size": src_info.get("size")},
            after_meta={"kind": src_info.get("kind"), "size": src_info.get("size")},
            actor=actor,
            run_id=run_id,
        )

    cross_device = False
    try:
        try:
            if overwrite:
                retry_win32_transient(lambda: os.replace(os_src, os_dst))
            else:
                retry_win32_transient(lambda: os.rename(os_src, os_dst))
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                if ledger_obj is not None and undo_id is not None:
                    ledger_obj.abort_mutation(undo_id, error=f"{type(exc).__name__}: {exc}")
                return {
                    "ok": False,
                    "source": src_norm,
                    "destination": dst_norm,
                    "error": type(exc).__name__,
                    "message": str(exc),
                    "winerror": getattr(exc, "winerror", None),
                }
            cross_device = True
            # Cross-volume safe move: copy into destination's parent then atomic replace
            if src_info.get("is_dir") and not src_info.get("is_symlink"):
                staging_dir = tempfile.mkdtemp(prefix=".gne-move-", dir=_os_path(dst_parent) if dst_parent else ".")
                os.rmdir(staging_dir)
                try:
                    shutil.copytree(os_src, staging_dir, symlinks=True)
                    if overwrite and os.path.lexists(os_dst):
                        if os.path.isdir(os_dst) and not os.path.islink(os_dst):
                            shutil.rmtree(os_dst)
                        else:
                            retry_win32_transient(lambda: os.unlink(os_dst))
                    retry_win32_transient(lambda: os.rename(staging_dir, os_dst))
                    retry_win32_transient(lambda: shutil.rmtree(os_src))
                except Exception:
                    if os.path.exists(staging_dir):
                        shutil.rmtree(staging_dir, ignore_errors=True)
                    raise
            else:
                with retry_win32_transient(lambda: open(os_src, "rb")) as sf:
                    raw_bytes = sf.read()
                atomic_write_bytes(dst_norm, raw_bytes, create_parents=False)
                retry_win32_transient(lambda: os.unlink(os_src))
    except BaseException as exc:
        if ledger_obj is not None and undo_id is not None:
            ledger_obj.abort_mutation(undo_id, error=f"{type(exc).__name__}: {exc}")
        raise

    if ledger_obj is not None and undo_id is not None:
        ledger_obj.finalize_mutation(
            undo_id,
            detail={"source": src_norm, "destination": dst_norm, "cross_device": cross_device},
        )

    return {
        "ok": True,
        "moved": True,
        "source": src_norm,
        "destination": dst_norm,
        "cross_device": cross_device,
        "sha256": src_sha256,
        "undo_id": undo_id,
        "run_id": run_id,
    }
