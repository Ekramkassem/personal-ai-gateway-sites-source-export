"""Exact-match block editor with fast line-windowed diagnostic diff and SQLite WAL undo.

edit_block MUST mutate exact matches only; fuzzy matching is strictly diagnostic.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import time
from typing import Any

from . import fs as _fs

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")
_MAX_DIAG_WINDOWS = 25
_MAX_WINDOW_CHARS = 12000
_DIAG_TIME_BUDGET_S = 0.50
DEFAULT_MAX_EDIT_BYTES = 16 * 1024 * 1024  # 16 MiB cap for in-memory block edit


def _find_exact_matches(haystack: str, needle: str) -> list[tuple[int, int]]:
    """Return non-overlapping (start, end) character spans of exact `needle` in `haystack`."""
    spans: list[tuple[int, int]] = []
    step = len(needle)
    pos = 0
    while True:
        idx = haystack.find(needle, pos)
        if idx == -1:
            break
        spans.append((idx, idx + step))
        pos = idx + step
    return spans


def _lf_index_to_raw_index_map(raw_text: str) -> list[int]:
    """Map each character index in `raw_text.replace('\\r\\n', '\\n')` to `raw_text` index."""
    mapping: list[int] = []
    i = 0
    n = len(raw_text)
    while i < n:
        if raw_text[i] == "\r" and i + 1 < n and raw_text[i + 1] == "\n":
            mapping.append(i)
            i += 2
        else:
            mapping.append(i)
            i += 1
    mapping.append(n)  # sentinel for end-of-string slice
    return mapping


def _line_number_at(text: str, char_idx: int) -> int:
    """Return 1-based line number for `char_idx` in `text`."""
    return text.count("\n", 0, char_idx) + 1


def diagnose_fuzzy_match(
    file_text: str,
    old_string: str,
    *,
    context_lines: int = 3,
    max_candidates: int = 3,
    time_budget_s: float = _DIAG_TIME_BUDGET_S,
) -> dict[str, Any]:
    """Find best approximate line-windowed candidates for diagnostic diff only.

    Never mutates files and avoids O(N*M) character-level global Levenshtein.
    """
    t0 = time.monotonic()
    hay_lf = file_text.replace("\r\n", "\n").replace("\r", "\n")
    needle_lf = old_string.replace("\r\n", "\n").replace("\r", "\n")

    hay_lines = hay_lf.splitlines()
    needle_lines = needle_lf.splitlines()
    n_hay = len(hay_lines)
    k = max(1, len(needle_lines))

    if n_hay == 0 or not needle_lines:
        return {
            "diagnostic_only": True,
            "candidates": [],
            "message": "File is empty or search block has no lines.",
        }

    # Build O(N) anchor scores using stripped lines and token overlap
    needle_stripped_pos: dict[str, list[int]] = {}
    for idx, ln in enumerate(needle_lines):
        s = ln.strip()
        if s:
            needle_stripped_pos.setdefault(s, []).append(idx)

    needle_tokens = sorted(set(_TOKEN_RE.findall(needle_lf[:_MAX_WINDOW_CHARS])), key=len, reverse=True)[:12]
    anchor_scores: dict[int, float] = {}
    scan_deadline = t0 + (time_budget_s * 0.7)

    for i, ln in enumerate(hay_lines):
        if (i & 4095) == 0 and time.monotonic() > scan_deadline:
            break
        s = ln.strip()
        if not s:
            continue
        if s in needle_stripped_pos:
            for n_idx in needle_stripped_pos[s][:3]:
                win_start = max(0, min(n_hay - 1, i - n_idx))
                anchor_scores[win_start] = anchor_scores.get(win_start, 0.0) + 3.0
        elif needle_tokens:
            hits = sum(1 for tok in needle_tokens if tok in ln)
            if hits:
                win_start = max(0, i - min(i, k // 2))
                anchor_scores[win_start] = anchor_scores.get(win_start, 0.0) + (hits / len(needle_tokens))

    # If small file and no strong anchors, seed evenly across windows
    if not anchor_scores and n_hay <= 400:
        step = max(1, k // 2)
        for start in range(0, n_hay, step):
            anchor_scores[start] = 0.1

    # Deduplicate nearby candidate starts so we evaluate distinct regions
    sorted_starts = sorted(anchor_scores.items(), key=lambda item: (-item[1], item[0]))
    chosen_starts: list[int] = []
    min_gap = max(1, k // 2)
    for start, _score in sorted_starts:
        if any(abs(start - prev) < min_gap for prev in chosen_starts):
            continue
        chosen_starts.append(start)
        if len(chosen_starts) >= _MAX_DIAG_WINDOWS:
            break

    needle_sample = needle_lf[:_MAX_WINDOW_CHARS]
    scored_windows: list[tuple[float, int, int, list[str]]] = []

    for start in chosen_starts:
        if time.monotonic() - t0 > time_budget_s:
            break
        # Check slight window width variations (k, k+1) in case of extra/missing line
        win_end = min(n_hay, start + k)
        win_lines = hay_lines[start:win_end]
        win_text = "\n".join(win_lines)[:_MAX_WINDOW_CHARS]
        sm = difflib.SequenceMatcher(None, win_text, needle_sample, autojunk=False)
        if sm.quick_ratio() < 0.2:
            continue
        ratio = sm.ratio()
        scored_windows.append((ratio, start, win_end, win_lines))

    scored_windows.sort(key=lambda item: (-item[0], item[1]))

    candidates: list[dict[str, Any]] = []
    for ratio, start, win_end, win_lines in scored_windows[:max_candidates]:
        if ratio < 0.2:
            continue
        ctx_start = max(0, start - context_lines)
        ctx_end = min(n_hay, win_end + context_lines)
        diff_lines = list(
            difflib.unified_diff(
                win_lines,
                needle_lines,
                fromfile=f"actual_lines_{start + 1}_{win_end}",
                tofile="expected_old_string",
                lineterm="",
                n=max(1, context_lines),
            )
        )
        candidates.append(
            {
                "line_start": start + 1,
                "line_end": win_end,
                "similarity": round(ratio, 4),
                "context_line_start": ctx_start + 1,
                "context_line_end": ctx_end,
                "actual_snippet": "\n".join(hay_lines[ctx_start:ctx_end])[:2000],
                "diff": "\n".join(diff_lines[:80]),
            }
        )

    return {
        "diagnostic_only": True,
        "never_auto_applied": True,
        "lines_scanned": n_hay,
        "candidates": candidates,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }


def _build_edit_diff(before_text: str, after_text: str, path: str, context_lines: int) -> str:
    """Build a bounded unified diff for a successful edit."""
    before_lines = before_text.replace("\r\n", "\n").splitlines()
    after_lines = after_text.replace("\r\n", "\n").splitlines()
    diff = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{os.path.basename(path)}",
            tofile=f"b/{os.path.basename(path)}",
            lineterm="",
            n=max(0, context_lines),
        )
    )
    if len(diff) > 200:
        diff = diff[:200] + [f"... ({len(diff) - 200} more diff lines truncated)"]
    return "\n".join(diff)


def edit_block(
    path: str | os.PathLike[str],
    old_string: str,
    new_string: str,
    expected_replacements: int = 1,
    expected_sha256: str | None = None,
    run_id: str | None = None,
    *,
    encoding: str = "utf-8",
    newline: str = "preserve",
    preserve_bom: bool = True,
    ledger: Any = None,
    record_ledger: bool = True,
    dry_run: bool = False,
    context_lines: int = 3,
    max_fuzzy_candidates: int = 3,
    max_bytes: int = DEFAULT_MAX_EDIT_BYTES,
    actor: str = "gne",
) -> dict[str, Any]:
    """Replace exact matches of `old_string` with `new_string`, preserving BOM and CRLF/LF.

    Strictly exact-match-only: rejects 0 matches or match_count != expected_replacements.
    """
    if not isinstance(old_string, str) or not old_string:
        raise ValueError("old_string must be a non-empty string")
    if not isinstance(new_string, str):
        raise ValueError("new_string must be a string")
    if isinstance(expected_replacements, bool) or not isinstance(expected_replacements, int) or expected_replacements < 1:
        raise ValueError("expected_replacements must be an integer >= 1")
    if max_bytes <= 0:
        raise ValueError("max_bytes must be > 0")

    norm = _fs.normalize_path(path)
    info = _fs.get_file_info(norm)
    if not info.get("exists"):
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": "not_found",
            "message": f"File does not exist: {norm}",
        }
    if info.get("is_dir"):
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": "is_directory",
            "message": f"Target is a directory: {norm}",
        }
    ledger_obj = None
    if record_ledger and not dry_run:
        if ledger is None:
            from . import ledger as _ledger

            ledger_obj = _ledger.get_default_ledger()
        else:
            ledger_obj = ledger

    if ledger_obj is not None and int(info.get("size", 0)) > ledger_obj.max_blob_bytes:
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": "preimage_exceeds_ledger_limit",
            "size": info.get("size"),
            "max_blob_bytes": ledger_obj.max_blob_bytes,
            "message": (
                f"File size ({info.get('size')} bytes) exceeds ledger max_blob_bytes "
                f"({ledger_obj.max_blob_bytes}); refusing mutation without durable before-image"
            ),
        }

    if int(info.get("size", 0)) > max_bytes:
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": "file_too_large",
            "size": info.get("size"),
            "max_bytes": max_bytes,
            "message": f"File size ({info.get('size')} bytes) exceeds edit max_bytes ({max_bytes})",
        }

    read_cap = min(max_bytes, ledger_obj.max_blob_bytes) if ledger_obj is not None else max_bytes
    try:
        before_sha256, before_bytes = _fs._file_sha256(norm, max_bytes=read_cap)
    except ValueError:
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": "file_too_large" if max_bytes <= read_cap else "preimage_exceeds_ledger_limit",
            "max_bytes": read_cap,
            "message": f"File grew beyond cap ({read_cap})",
        }

    if expected_sha256 is not None and before_sha256 != expected_sha256:
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": "sha256_mismatch",
            "expected_sha256": expected_sha256,
            "actual_sha256": before_sha256,
        }

    bom_bytes, bom_name, bom_encoding = _fs.detect_bom(before_bytes[:4])
    effective_encoding = bom_encoding or encoding or "utf-8"
    if not preserve_bom:
        bom_bytes = b""
        bom_name = None

    if _fs._looks_binary(before_bytes, effective_encoding):
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": "binary_file",
            "message": f"Refusing text edit_block on binary file: {norm}",
        }

    payload = before_bytes[len(bom_bytes) :] if bom_bytes else before_bytes
    try:
        raw_text = payload.decode(effective_encoding, errors="strict")
    except UnicodeDecodeError as exc:
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": "decode_error",
            "encoding": effective_encoding,
            "message": str(exc),
        }

    file_nl_style = _fs.detect_newline_style(raw_text)
    if newline == "preserve":
        target_nl = _fs.dominant_newline_str(file_nl_style, default="\n")
    elif newline in ("crlf", "\r\n"):
        target_nl = "\r\n"
    elif newline in ("lf", "\n"):
        target_nl = "\n"
    elif newline in ("cr", "\r"):
        target_nl = "\r"
    else:
        raise ValueError(f"Unsupported newline option: {newline!r}")

    # Exact match in raw text first
    spans = _find_exact_matches(raw_text, old_string)
    used_lf_view = False
    if not spans and "\r\n" in raw_text and "\r\n" not in old_string:
        # Allow LF-delimited old_string to match CRLF file lines *character-for-character*
        lf_text = raw_text.replace("\r\n", "\n")
        lf_spans = _find_exact_matches(lf_text, old_string)
        if lf_spans:
            idx_map = _lf_index_to_raw_index_map(raw_text)
            spans = [(idx_map[s], idx_map[e]) for s, e in lf_spans]
            used_lf_view = True

    match_count = len(spans)
    if match_count == 0:
        diag = diagnose_fuzzy_match(raw_text, old_string, context_lines=context_lines, max_candidates=max_fuzzy_candidates)
        if ledger_obj is not None:
            ledger_obj.record_audit(
                action="edit",
                status="rejected",
                target=norm,
                actor=actor,
                run_id=run_id,
                detail={
                    "reason": "no_exact_match",
                    "expected_replacements": expected_replacements,
                    "match_count": 0,
                    "before_sha256": before_sha256,
                },
            )
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": "no_exact_match",
            "match_count": 0,
            "expected_replacements": expected_replacements,
            "before_sha256": before_sha256,
            "diagnostic": diag,
        }

    if match_count != expected_replacements:
        reason = "ambiguous_match" if match_count > expected_replacements else "replacement_count_mismatch"
        locations = [
            {"line": _line_number_at(raw_text, s), "start": s, "end": e}
            for s, e in spans[:20]
        ]
        if ledger_obj is not None:
            ledger_obj.record_audit(
                action="edit",
                status="rejected",
                target=norm,
                actor=actor,
                run_id=run_id,
                detail={
                    "reason": reason,
                    "expected_replacements": expected_replacements,
                    "match_count": match_count,
                    "before_sha256": before_sha256,
                },
            )
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": reason,
            "match_count": match_count,
            "expected_replacements": expected_replacements,
            "before_sha256": before_sha256,
            "match_locations": locations,
        }

    replacement_text = new_string
    if newline == "preserve":
        if file_nl_style == "crlf" and "\r\n" not in new_string and "\n" in new_string:
            replacement_text = _fs.normalize_text_newlines(new_string, "\r\n")
        elif used_lf_view and "\r\n" not in new_string and "\n" in new_string:
            replacement_text = _fs.normalize_text_newlines(new_string, "\r\n")
        elif file_nl_style == "lf" and "\r\n" in new_string:
            replacement_text = _fs.normalize_text_newlines(new_string, "\n")
    else:
        replacement_text = _fs.normalize_text_newlines(new_string, target_nl)

    # Apply exact span replacements
    parts: list[str] = []
    cursor = 0
    for s, e in spans:
        parts.append(raw_text[cursor:s])
        parts.append(replacement_text)
        cursor = e
    parts.append(raw_text[cursor:])
    updated_text = "".join(parts)

    if newline != "preserve":
        updated_text = _fs.normalize_text_newlines(updated_text, target_nl)

    # Re-attach original BOM if present
    text_for_encode = updated_text[1:] if (bom_bytes and updated_text.startswith("\ufeff")) else updated_text
    out_bytes = bom_bytes + text_for_encode.encode(effective_encoding)
    after_sha256 = hashlib.sha256(out_bytes).hexdigest()
    diff_text = _build_edit_diff(raw_text, updated_text, norm, context_lines)

    if dry_run:
        return {
            "ok": True,
            "applied": False,
            "dry_run": True,
            "path": norm,
            "replacements": match_count,
            "before_sha256": before_sha256,
            "after_sha256": after_sha256,
            "encoding": effective_encoding,
            "bom": bom_name,
            "newline": _fs.detect_newline_style(updated_text),
            "diff": diff_text,
        }

    # Re-verify file didn't change under us before persisting preimage and writing
    current_sha256 = _fs.file_sha256(norm)
    if current_sha256 != before_sha256:
        return {
            "ok": False,
            "applied": False,
            "path": norm,
            "error": "concurrent_modification",
            "expected_sha256": before_sha256,
            "actual_sha256": current_sha256,
        }

    after_nl_style = _fs.detect_newline_style(updated_text)
    undo_id: str | None = None
    if ledger_obj is not None:
        # Phase 1: Durably store before/after blobs + pending row BEFORE atomic file replace
        undo_id = ledger_obj.prepare_mutation(
            op="edit",
            path=norm,
            before_bytes=before_bytes,
            after_bytes=out_bytes,
            before_sha256=before_sha256,
            after_sha256=after_sha256,
            before_meta={"encoding": effective_encoding, "bom": bom_name, "newline": file_nl_style, "size": len(before_bytes)},
            after_meta={"encoding": effective_encoding, "bom": bom_name, "newline": after_nl_style, "size": len(out_bytes)},
            actor=actor,
            run_id=run_id,
            require_before_blob=True,
        )

    try:
        _fs.atomic_write_bytes(norm, out_bytes, create_parents=False)
    except BaseException as exc:
        if ledger_obj is not None and undo_id is not None:
            ledger_obj.abort_mutation(undo_id, error=f"{type(exc).__name__}: {exc}")
        raise

    if ledger_obj is not None and undo_id is not None:
        # Phase 2: Mark committed + record redacted audit after atomic replace succeeds
        ledger_obj.finalize_mutation(
            undo_id,
            detail={
                "replacements": match_count,
                "encoding": effective_encoding,
                "bom": bom_name,
                "newline": after_nl_style,
            },
        )

    return {
        "ok": True,
        "applied": True,
        "path": norm,
        "replacements": match_count,
        "before_sha256": before_sha256,
        "after_sha256": after_sha256,
        "undo_id": undo_id,
        "run_id": run_id,
        "encoding": effective_encoding,
        "bom": bom_name,
        "newline": after_nl_style,
        "diff": diff_text,
    }


def undo_edit(
    undo_id: str,
    *,
    force: bool = False,
    ledger: Any = None,
    actor: str = "gne",
    run_id: str | None = None,
) -> dict[str, Any]:
    """Revert a recorded edit/write/move by `undo_id` using the SQLite WAL undo ring."""
    if not isinstance(undo_id, str) or not undo_id.strip():
        raise ValueError("undo_id must be a non-empty string")
    if ledger is None:
        from . import ledger as _ledger

        ledger_obj = _ledger.get_default_ledger()
    else:
        ledger_obj = ledger
    return ledger_obj.undo(undo_id, force=force, actor=actor, run_id=run_id)
