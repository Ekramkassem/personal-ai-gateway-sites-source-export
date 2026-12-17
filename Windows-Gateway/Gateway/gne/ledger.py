"""Bounded content-addressed undo ring and redacted audit ledger in SQLite WAL.

Package import-light: stdlib only at import time, lazy DB initialization.
Supports two-phase prepare/finalize mutation durability and startup reconciliation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_MAX_UNDO_ENTRIES = 200
DEFAULT_MAX_BLOB_TOTAL_BYTES = 64 * 1024 * 1024  # 64 MiB
DEFAULT_MAX_BLOB_BYTES = 16 * 1024 * 1024  # 16 MiB per snapshot (matches edit_block max_bytes)
DEFAULT_MAX_AGE_SECONDS = 30 * 86400.0  # 30 days
DEFAULT_MAX_AUDIT_ENTRIES = 5000

_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:password|passwd|pwd|secret|token|api_?key|access_?key|secret_?key|"
    r"private_?key|authorization|auth_?header|cookie|credential|bearer|session_?key)(?:$|_)",
    re.IGNORECASE,
)
_CONTENT_KEY_NAMES = frozenset(
    {
        "content",
        "raw_content",
        "before_content",
        "after_content",
        "old_string",
        "new_string",
        "old_text",
        "new_text",
        "diff",
        "snippet",
        "line_text",
        "raw_text",
    }
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]{8,}=*"),
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16})\b"
    ),
    re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)"),
)


def default_ledger_db_path() -> Path:
    """Resolve default ledger SQLite path without creating directories on import."""
    override = os.environ.get("GNE_LEDGER_DB")
    if override:
        return Path(override)
    # Gateway/gne/ledger.py -> repo_root/Memory/gne_ledger.sqlite3
    return Path(__file__).resolve().parent.parent.parent / "Memory" / "gne_ledger.sqlite3"


def redact_text(text: str, *, max_len: int = 512) -> str:
    """Scrub secret patterns from a text string and bound length."""
    cleaned = text
    for idx, pat in enumerate(_SECRET_PATTERNS):
        if idx == 1:
            cleaned = pat.sub(r"\1[REDACTED]", cleaned)
        elif idx == 3:
            cleaned = pat.sub(r"\1[REDACTED]\3", cleaned)
        else:
            cleaned = pat.sub("[REDACTED]", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len] + "...[TRUNCATED]"
    return cleaned


def redact_value(value: Any, *, key: str | None = None, depth: int = 0) -> Any:
    """Recursively redact secrets and raw file/edit payloads for audit storage."""
    if depth > 6:
        return "[TRUNCATED_DEPTH]"

    if key is not None:
        key_lower = key.lower()
        if _SENSITIVE_KEY_RE.search(key_lower):
            return "[REDACTED]"
        if key_lower in _CONTENT_KEY_NAMES and value is not None:
            if isinstance(value, (bytes, bytearray)):
                raw = bytes(value)
                return {
                    "redacted": True,
                    "bytes": len(raw),
                    "sha256_prefix": hashlib.sha256(raw).hexdigest()[:12],
                }
            text = str(value)
            return {
                "redacted": True,
                "length": len(text),
                "sha256_prefix": hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12],
            }

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        return {
            "redacted": True,
            "bytes": len(raw),
            "sha256_prefix": hashlib.sha256(raw).hexdigest()[:12],
        }
    if isinstance(value, Path):
        return redact_text(str(value))
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 64:
                out["_truncated_keys"] = len(value) - 64
                break
            k_str = str(k)
            out[k_str] = redact_value(v, key=k_str, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        seq = list(value)
        items = [redact_value(item, depth=depth + 1) for item in seq[:64]]
        if len(seq) > 64:
            items.append(f"...(+{len(seq) - 64} more)")
        return items
    return redact_text(repr(value))


class Ledger:
    """SQLite WAL content-addressed undo ring and redacted audit log."""

    def __init__(
        self,
        db_path: str | os.PathLike[str] | None = None,
        *,
        max_undo_entries: int = DEFAULT_MAX_UNDO_ENTRIES,
        max_blob_total_bytes: int = DEFAULT_MAX_BLOB_TOTAL_BYTES,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
        max_age_seconds: float | None = DEFAULT_MAX_AGE_SECONDS,
        max_audit_entries: int = DEFAULT_MAX_AUDIT_ENTRIES,
    ) -> None:
        if max_undo_entries < 1:
            raise ValueError("max_undo_entries must be >= 1")
        if max_blob_total_bytes < 0:
            raise ValueError("max_blob_total_bytes must be >= 0")
        if max_blob_bytes < 0:
            raise ValueError("max_blob_bytes must be >= 0")
        if max_audit_entries < 1:
            raise ValueError("max_audit_entries must be >= 1")

        self.db_path = Path(db_path) if db_path is not None else default_ledger_db_path()
        self.max_undo_entries = int(max_undo_entries)
        self.max_blob_total_bytes = int(max_blob_total_bytes)
        self.max_blob_bytes = int(max_blob_bytes)
        self.max_age_seconds = float(max_age_seconds) if max_age_seconds is not None else None
        self.max_audit_entries = int(max_audit_entries)
        self._lock = threading.RLock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._initialized:
            return
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS blobs (
                sha256 TEXT PRIMARY KEY,
                size_bytes INTEGER NOT NULL,
                stored_bytes INTEGER NOT NULL,
                compressed INTEGER NOT NULL DEFAULT 1,
                data BLOB NOT NULL,
                created_at REAL NOT NULL,
                last_referenced_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS undo_ring (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                undo_id TEXT UNIQUE NOT NULL,
                op TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'committed',
                path TEXT NOT NULL,
                dst_path TEXT,
                before_sha256 TEXT,
                after_sha256 TEXT,
                before_blob_stored INTEGER NOT NULL DEFAULT 0,
                after_blob_stored INTEGER NOT NULL DEFAULT 0,
                before_meta_json TEXT,
                after_meta_json TEXT,
                actor TEXT NOT NULL DEFAULT 'gne',
                run_id TEXT,
                undone_at REAL,
                undone_by_id TEXT,
                created_at REAL NOT NULL,
                updated_at REAL
            )
            """
        )
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(undo_ring)").fetchall()}
        if "status" not in cols:
            conn.execute("ALTER TABLE undo_ring ADD COLUMN status TEXT NOT NULL DEFAULT 'committed'")
        if "updated_at" not in cols:
            conn.execute("ALTER TABLE undo_ring ADD COLUMN updated_at REAL")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_undo_ring_path ON undo_ring(path, seq DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_undo_ring_run_id ON undo_ring(run_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_undo_ring_status ON undo_ring(status, seq DESC)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT UNIQUE NOT NULL,
                ts REAL NOT NULL,
                action TEXT NOT NULL,
                actor TEXT NOT NULL,
                run_id TEXT,
                target TEXT,
                status TEXT NOT NULL,
                detail_json TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_ts ON audit_log(ts DESC, seq DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_action ON audit_log(action, seq DESC)")
        self._initialized = True

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._ensure_schema(conn)
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                self._ensure_schema(conn)
                yield conn
            finally:
                conn.close()

    def _store_blob(self, conn: sqlite3.Connection, raw: bytes | None, sha256: str | None, now: float) -> bool:
        if raw is None or len(raw) > self.max_blob_bytes:
            return False
        digest = sha256 or hashlib.sha256(raw).hexdigest()
        existing = conn.execute("SELECT 1 FROM blobs WHERE sha256 = ?", (digest,)).fetchone()
        if existing is not None:
            conn.execute("UPDATE blobs SET last_referenced_at = ? WHERE sha256 = ?", (now, digest))
            return True
        compressed_bytes = zlib.compress(raw, level=6)
        if len(compressed_bytes) < len(raw):
            stored = compressed_bytes
            is_comp = 1
        else:
            stored = raw
            is_comp = 0
        conn.execute(
            """
            INSERT INTO blobs(sha256, size_bytes, stored_bytes, compressed, data, created_at, last_referenced_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (digest, len(raw), len(stored), is_comp, sqlite3.Binary(stored), now, now),
        )
        return True

    def _load_blob(self, conn: sqlite3.Connection, sha256: str) -> bytes | None:
        row = conn.execute("SELECT compressed, data FROM blobs WHERE sha256 = ?", (sha256,)).fetchone()
        if row is None:
            return None
        data = bytes(row["data"])
        if row["compressed"]:
            return zlib.decompress(data)
        return data

    def _enforce_retention_tx(self, conn: sqlite3.Connection, now: float) -> dict[str, int]:
        removed_undo = 0
        removed_audit = 0
        removed_blobs = 0

        if self.max_age_seconds is not None:
            cutoff = now - self.max_age_seconds
            cur = conn.execute("DELETE FROM undo_ring WHERE created_at < ? AND status != 'pending'", (cutoff,))
            removed_undo += cur.rowcount
            cur = conn.execute("DELETE FROM audit_log WHERE ts < ?", (cutoff,))
            removed_audit += cur.rowcount

        # Enforce max_undo_entries ring bound (preserve any in-flight pending entry)
        cur = conn.execute(
            """
            DELETE FROM undo_ring
            WHERE status != 'pending'
              AND seq NOT IN (
                SELECT seq FROM undo_ring ORDER BY seq DESC LIMIT ?
            )
            """,
            (self.max_undo_entries,),
        )
        removed_undo += cur.rowcount

        # Enforce max_audit_entries bound
        cur = conn.execute(
            """
            DELETE FROM audit_log
            WHERE seq NOT IN (
                SELECT seq FROM audit_log ORDER BY seq DESC LIMIT ?
            )
            """,
            (self.max_audit_entries,),
        )
        removed_audit += cur.rowcount

        # GC unreferenced blobs
        cur = conn.execute(
            """
            DELETE FROM blobs
            WHERE sha256 NOT IN (
                SELECT before_sha256 FROM undo_ring WHERE before_sha256 IS NOT NULL AND before_blob_stored = 1 AND status != 'aborted'
                UNION
                SELECT after_sha256 FROM undo_ring WHERE after_sha256 IS NOT NULL AND after_blob_stored = 1 AND status != 'aborted'
            )
            """
        )
        removed_blobs += cur.rowcount

        # Enforce max_blob_total_bytes by evicting oldest non-pending undo_ring entries while preserving latest entry
        while True:
            total_row = conn.execute("SELECT COALESCE(SUM(stored_bytes), 0) AS total FROM blobs").fetchone()
            total_bytes = int(total_row["total"]) if total_row else 0
            if total_bytes <= self.max_blob_total_bytes:
                break
            oldest = conn.execute(
                """
                SELECT seq FROM undo_ring
                WHERE status != 'pending'
                  AND seq < (SELECT COALESCE(MAX(seq), 0) FROM undo_ring)
                ORDER BY seq ASC LIMIT 1
                """
            ).fetchone()
            if oldest is None:
                break
            conn.execute("DELETE FROM undo_ring WHERE seq = ?", (oldest["seq"],))
            removed_undo += 1
            cur = conn.execute(
                """
                DELETE FROM blobs
                WHERE sha256 NOT IN (
                    SELECT before_sha256 FROM undo_ring WHERE before_sha256 IS NOT NULL AND before_blob_stored = 1 AND status != 'aborted'
                    UNION
                    SELECT after_sha256 FROM undo_ring WHERE after_sha256 IS NOT NULL AND after_blob_stored = 1 AND status != 'aborted'
                )
                """
            )
            removed_blobs += cur.rowcount

        return {
            "removed_undo": removed_undo,
            "removed_audit": removed_audit,
            "removed_blobs": removed_blobs,
        }

    def record_audit(
        self,
        *,
        action: str,
        status: str = "ok",
        target: str | None = None,
        actor: str = "gne",
        run_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> str:
        """Append a redacted audit entry and enforce retention."""
        event_id = uuid.uuid4().hex
        now = time.time()
        redacted_target = redact_text(target) if target is not None else None
        redacted_detail = redact_value(detail or {})
        detail_json = json.dumps(redacted_detail, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO audit_log(event_id, ts, action, actor, run_id, target, status, detail_json)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, now, action, actor, run_id, redacted_target, status, detail_json),
            )
            self._enforce_retention_tx(conn, now)
        return event_id

    def prepare_mutation(
        self,
        *,
        op: str,
        path: str,
        dst_path: str | None = None,
        before_bytes: bytes | None = None,
        after_bytes: bytes | None = None,
        before_sha256: str | None = None,
        after_sha256: str | None = None,
        before_meta: dict[str, Any] | None = None,
        after_meta: dict[str, Any] | None = None,
        actor: str = "gne",
        run_id: str | None = None,
        require_before_blob: bool = False,
    ) -> str:
        """Phase 1 of durable mutation: persist before/after blobs + pending undo row before disk write."""
        undo_id = uuid.uuid4().hex
        now = time.time()

        if before_bytes is not None and before_sha256 is None:
            before_sha256 = hashlib.sha256(before_bytes).hexdigest()
        if after_bytes is not None and after_sha256 is None:
            after_sha256 = hashlib.sha256(after_bytes).hexdigest()

        if require_before_blob and (before_sha256 is not None or before_bytes is not None):
            if before_bytes is None or len(before_bytes) > self.max_blob_bytes:
                raise ValueError(
                    f"Cannot persist durable before-image exceeding max_blob_bytes ({self.max_blob_bytes})"
                )

        before_meta_json = json.dumps(redact_value(before_meta), sort_keys=True) if before_meta is not None else None
        after_meta_json = json.dumps(redact_value(after_meta), sort_keys=True) if after_meta is not None else None

        with self._write_tx() as conn:
            before_stored = 1 if self._store_blob(conn, before_bytes, before_sha256, now) else 0
            after_stored = 1 if self._store_blob(conn, after_bytes, after_sha256, now) else 0
            if require_before_blob and before_sha256 is not None and before_stored != 1:
                raise ValueError("Failed to store required durable before-image blob")
            conn.execute(
                """
                INSERT INTO undo_ring(
                    undo_id, op, status, path, dst_path,
                    before_sha256, after_sha256,
                    before_blob_stored, after_blob_stored,
                    before_meta_json, after_meta_json,
                    actor, run_id, created_at, updated_at
                ) VALUES(?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    undo_id,
                    op,
                    path,
                    dst_path,
                    before_sha256,
                    after_sha256,
                    before_stored,
                    after_stored,
                    before_meta_json,
                    after_meta_json,
                    actor,
                    run_id,
                    now,
                    now,
                ),
            )
        return undo_id

    def finalize_mutation(
        self,
        undo_id: str,
        *,
        detail: dict[str, Any] | None = None,
    ) -> str:
        """Phase 2a: mark a prepared mutation committed after atomic replace succeeds."""
        now = time.time()
        event_id = uuid.uuid4().hex
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM undo_ring WHERE undo_id = ?", (undo_id,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown prepared undo_id: {undo_id}")
            conn.execute(
                "UPDATE undo_ring SET status = 'committed', updated_at = ? WHERE undo_id = ?",
                (now, undo_id),
            )
            audit_payload = redact_value(
                {
                    **(detail or {}),
                    "undo_id": undo_id,
                    "before_sha256": row["before_sha256"],
                    "after_sha256": row["after_sha256"],
                }
            )
            detail_json = json.dumps(audit_payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO audit_log(event_id, ts, action, actor, run_id, target, status, detail_json)
                VALUES(?, ?, ?, ?, ?, ?, 'ok', ?)
                """,
                (
                    event_id,
                    now,
                    row["op"],
                    row["actor"],
                    row["run_id"],
                    redact_text(row["dst_path"] or row["path"]),
                    detail_json,
                ),
            )
            self._enforce_retention_tx(conn, now)
        return event_id

    def abort_mutation(
        self,
        undo_id: str,
        *,
        error: str = "aborted",
        detail: dict[str, Any] | None = None,
    ) -> str:
        """Phase 2b: mark a prepared mutation aborted if disk write failed before replace."""
        now = time.time()
        event_id = uuid.uuid4().hex
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM undo_ring WHERE undo_id = ?", (undo_id,)).fetchone()
            if row is None:
                return event_id
            conn.execute(
                "UPDATE undo_ring SET status = 'aborted', updated_at = ? WHERE undo_id = ?",
                (now, undo_id),
            )
            audit_payload = redact_value(
                {
                    **(detail or {}),
                    "undo_id": undo_id,
                    "error": error,
                    "before_sha256": row["before_sha256"],
                    "after_sha256": row["after_sha256"],
                }
            )
            detail_json = json.dumps(audit_payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO audit_log(event_id, ts, action, actor, run_id, target, status, detail_json)
                VALUES(?, ?, ?, ?, ?, ?, 'error', ?)
                """,
                (
                    event_id,
                    now,
                    row["op"],
                    row["actor"],
                    row["run_id"],
                    redact_text(row["dst_path"] or row["path"]),
                    detail_json,
                ),
            )
            self._enforce_retention_tx(conn, now)
        return event_id

    def reconcile_pending(self) -> dict[str, Any]:
        """Reconcile any crashed 'pending' mutations against actual on-disk state."""
        from . import fs as _fs

        with self._read_conn() as conn:
            pending_rows = [
                dict(r)
                for r in conn.execute("SELECT * FROM undo_ring WHERE status = 'pending' ORDER BY seq ASC").fetchall()
            ]
        if not pending_rows:
            return {"reconciled": 0, "committed": 0, "aborted": 0, "needs_review": 0}

        committed = 0
        aborted = 0
        needs_review = 0
        now = time.time()

        with self._write_tx() as conn:
            for entry in pending_rows:
                uid = entry["undo_id"]
                op = entry["op"]
                path = entry["path"]
                dst = entry["dst_path"]

                new_status = "needs_review"
                if op == "move" and dst:
                    src_exists = os.path.lexists(_fs._os_path(path))
                    dst_exists = os.path.lexists(_fs._os_path(dst))
                    if dst_exists and not src_exists:
                        new_status = "committed"
                    elif src_exists and not dst_exists:
                        new_status = "aborted"
                else:
                    exists = os.path.lexists(_fs._os_path(path))
                    disk_sha: str | None = None
                    if exists:
                        try:
                            disk_sha = _fs.file_sha256(path)
                        except OSError:
                            disk_sha = None
                    if entry["after_sha256"] is not None and disk_sha == entry["after_sha256"]:
                        new_status = "committed"
                    elif (entry["before_sha256"] is None and not exists) or (
                        entry["before_sha256"] is not None and disk_sha == entry["before_sha256"]
                    ):
                        new_status = "aborted"

                conn.execute("UPDATE undo_ring SET status = ?, updated_at = ? WHERE undo_id = ?", (new_status, now, uid))
                if new_status == "committed":
                    committed += 1
                elif new_status == "aborted":
                    aborted += 1
                else:
                    needs_review += 1
            self._enforce_retention_tx(conn, now)

        return {
            "reconciled": len(pending_rows),
            "committed": committed,
            "aborted": aborted,
            "needs_review": needs_review,
        }

    def record_mutation(
        self,
        *,
        op: str,
        path: str,
        dst_path: str | None = None,
        before_bytes: bytes | None = None,
        after_bytes: bytes | None = None,
        before_sha256: str | None = None,
        after_sha256: str | None = None,
        before_meta: dict[str, Any] | None = None,
        after_meta: dict[str, Any] | None = None,
        actor: str = "gne",
        run_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> str:
        """Record a committed mutation in one transaction (legacy convenience wrapper)."""
        undo_id = self.prepare_mutation(
            op=op,
            path=path,
            dst_path=dst_path,
            before_bytes=before_bytes,
            after_bytes=after_bytes,
            before_sha256=before_sha256,
            after_sha256=after_sha256,
            before_meta=before_meta,
            after_meta=after_meta,
            actor=actor,
            run_id=run_id,
        )
        self.finalize_mutation(undo_id, detail=detail)
        return undo_id

    def undo(
        self,
        undo_id: str | None = None,
        *,
        force: bool = False,
        actor: str = "gne",
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Restore the prior file state for `undo_id` (or latest committed non-undone entry)."""
        from . import fs as _fs

        self.reconcile_pending()

        with self._read_conn() as conn:
            if undo_id is None:
                row = conn.execute(
                    "SELECT * FROM undo_ring WHERE status = 'committed' AND undone_at IS NULL ORDER BY seq DESC LIMIT 1"
                ).fetchone()
            else:
                row = conn.execute("SELECT * FROM undo_ring WHERE undo_id = ?", (undo_id,)).fetchone()
            if row is None:
                return {
                    "ok": False,
                    "undone": False,
                    "undo_id": undo_id,
                    "error": "undo_entry_not_found",
                }
            entry = dict(row)
            if entry["status"] == "aborted":
                return {
                    "ok": False,
                    "undone": False,
                    "undo_id": entry["undo_id"],
                    "error": "mutation_aborted",
                }
            if entry["undone_at"] is not None:
                return {
                    "ok": False,
                    "undone": False,
                    "undo_id": entry["undo_id"],
                    "error": "already_undone",
                    "undone_at": entry["undone_at"],
                }

            before_bytes: bytes | None = None
            if entry["before_blob_stored"] and entry["before_sha256"]:
                before_bytes = self._load_blob(conn, entry["before_sha256"])
                if before_bytes is None:
                    return {
                        "ok": False,
                        "undone": False,
                        "undo_id": entry["undo_id"],
                        "error": "before_blob_missing",
                    }

        op = entry["op"]
        target_path = entry["path"]
        dst_path = entry["dst_path"]

        if op == "move":
            if not dst_path or not os.path.lexists(_fs._os_path(dst_path)):
                return {
                    "ok": False,
                    "undone": False,
                    "undo_id": entry["undo_id"],
                    "error": "moved_destination_missing",
                    "destination": dst_path,
                }
            if os.path.lexists(_fs._os_path(target_path)) and not force:
                return {
                    "ok": False,
                    "undone": False,
                    "undo_id": entry["undo_id"],
                    "error": "original_path_occupied",
                    "path": target_path,
                }
            res = _fs.move_file(
                dst_path,
                target_path,
                run_id=run_id,
                overwrite=force,
                record_ledger=False,
            )
            if not res.get("ok"):
                return {
                    "ok": False,
                    "undone": False,
                    "undo_id": entry["undo_id"],
                    "error": res.get("error", "move_undo_failed"),
                    "detail": res,
                }
        else:
            if entry["before_sha256"] is not None and not entry["before_blob_stored"]:
                return {
                    "ok": False,
                    "undone": False,
                    "undo_id": entry["undo_id"],
                    "error": "snapshot_not_stored",
                    "message": "Original snapshot exceeded max_blob_bytes and was not stored",
                }

            exists_now = os.path.lexists(_fs._os_path(target_path))
            current_sha: str | None = None
            if exists_now:
                current_sha = _fs.file_sha256(target_path)

            if not force and entry["after_sha256"] is not None and current_sha != entry["after_sha256"]:
                return {
                    "ok": False,
                    "undone": False,
                    "undo_id": entry["undo_id"],
                    "error": "post_edit_conflict",
                    "path": target_path,
                    "expected_sha256": entry["after_sha256"],
                    "actual_sha256": current_sha,
                }

            if entry["before_sha256"] is None:
                if exists_now:
                    _fs.retry_win32_transient(lambda: os.unlink(_fs._os_path(target_path)))
            else:
                assert before_bytes is not None
                _fs.atomic_write_bytes(target_path, before_bytes, create_parents=True)

        now = time.time()
        undo_event_id = uuid.uuid4().hex
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE undo_ring SET undone_at = ?, undone_by_id = ?, updated_at = ? WHERE undo_id = ?",
                (now, undo_event_id, now, entry["undo_id"]),
            )
            detail_json = json.dumps(
                redact_value(
                    {
                        "reverted_undo_id": entry["undo_id"],
                        "reverted_op": op,
                        "restored_sha256": entry["before_sha256"],
                        "force": force,
                    }
                ),
                sort_keys=True,
                ensure_ascii=True,
                separators=(",", ":"),
            )
            conn.execute(
                """
                INSERT INTO audit_log(event_id, ts, action, actor, run_id, target, status, detail_json)
                VALUES(?, ?, 'undo', ?, ?, ?, 'ok', ?)
                """,
                (undo_event_id, now, actor, run_id, redact_text(target_path), detail_json),
            )
            self._enforce_retention_tx(conn, now)

        return {
            "ok": True,
            "undone": True,
            "undo_id": entry["undo_id"],
            "op": op,
            "path": target_path,
            "dst_path": dst_path,
            "restored_sha256": entry["before_sha256"],
            "audit_event_id": undo_event_id,
            "run_id": run_id,
        }

    def list_undo(
        self,
        *,
        limit: int = 20,
        include_undone: bool = False,
        include_aborted: bool = False,
        path: str | None = None,
    ) -> list[dict[str, Any]]:
        """List recent undo ring entries (metadata only)."""
        clauses: list[str] = []
        params: list[Any] = []
        if not include_undone:
            clauses.append("undone_at IS NULL")
        if not include_aborted:
            clauses.append("status != 'aborted'")
        if path is not None:
            clauses.append("path = ?")
            params.append(path)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, int(limit)))
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT seq, undo_id, op, status, path, dst_path, before_sha256, after_sha256,
                       before_blob_stored, after_blob_stored, actor, run_id, undone_at, created_at
                FROM undo_ring
                {where}
                ORDER BY seq DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def query_audit(
        self,
        *,
        limit: int = 50,
        action: str | None = None,
        since: float | None = None,
        run_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query redacted audit log entries."""
        clauses: list[str] = []
        params: list[Any] = []
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        if since is not None:
            clauses.append("ts >= ?")
            params.append(float(since))
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, int(limit)))
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT seq, event_id, ts, action, actor, run_id, target, status, detail_json
                FROM audit_log
                {where}
                ORDER BY seq DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["detail"] = json.loads(item.pop("detail_json"))
            out.append(item)
        return out

    def prune(self) -> dict[str, int]:
        """Explicitly run retention and blob garbage collection."""
        with self._write_tx() as conn:
            return self._enforce_retention_tx(conn, time.time())

    def stats(self) -> dict[str, Any]:
        """Return bounded summary statistics for the undo ring, blobs, and audit log."""
        with self._read_conn() as conn:
            undo_count = conn.execute("SELECT COUNT(*) FROM undo_ring WHERE status != 'aborted'").fetchone()[0]
            active_undo_count = conn.execute(
                "SELECT COUNT(*) FROM undo_ring WHERE status = 'committed' AND undone_at IS NULL"
            ).fetchone()[0]
            pending_count = conn.execute("SELECT COUNT(*) FROM undo_ring WHERE status = 'pending'").fetchone()[0]
            audit_count = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
            blob_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS raw_bytes, COALESCE(SUM(stored_bytes), 0) AS stored_bytes FROM blobs"
            ).fetchone()
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        return {
            "db_path": str(self.db_path),
            "journal_mode": journal_mode,
            "undo_entries": undo_count,
            "active_undo_entries": active_undo_count,
            "pending_undo_entries": pending_count,
            "audit_entries": audit_count,
            "blob_count": blob_row["cnt"],
            "blob_raw_bytes": blob_row["raw_bytes"],
            "blob_stored_bytes": blob_row["stored_bytes"],
            "limits": {
                "max_undo_entries": self.max_undo_entries,
                "max_blob_total_bytes": self.max_blob_total_bytes,
                "max_blob_bytes": self.max_blob_bytes,
                "max_age_seconds": self.max_age_seconds,
                "max_audit_entries": self.max_audit_entries,
            },
        }


_DEFAULT_LOCK = threading.Lock()
_DEFAULT_LEDGER: Ledger | None = None


def configure_default_ledger(db_path: str | os.PathLike[str] | None = None, **kwargs: Any) -> Ledger:
    """Configure or reset the process-wide default lazy Ledger."""
    global _DEFAULT_LEDGER
    with _DEFAULT_LOCK:
        _DEFAULT_LEDGER = Ledger(db_path, **kwargs)
        return _DEFAULT_LEDGER


def get_default_ledger() -> Ledger:
    """Lazily return the process-wide default Ledger without touching disk on import."""
    global _DEFAULT_LEDGER
    with _DEFAULT_LOCK:
        if _DEFAULT_LEDGER is None:
            _DEFAULT_LEDGER = Ledger()
        return _DEFAULT_LEDGER
