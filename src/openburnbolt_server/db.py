# SPDX-License-Identifier: GPL-3.0-or-later
"""Lean SQLite WAL (synchronous=FULL) store for OpenBurnBolt v1.0: tokens, drive state, and operations."""

from __future__ import annotations

import datetime
import hashlib
import hmac
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from openburnbolt_shared.schemas import Role

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS clients (
    client_id TEXT PRIMARY KEY,
    client_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'operator')),
    token_salt TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_seen_at TEXT,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS drive_meta (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    tray_change_epoch INTEGER NOT NULL DEFAULT 1,
    needs_reinspection INTEGER NOT NULL DEFAULT 0,
    reinspection_reason TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operations (
    operation_id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    operation_type TEXT NOT NULL,
    status TEXT NOT NULL,
    progress_pct REAL NOT NULL DEFAULT 0.0,
    phase_message TEXT NOT NULL DEFAULT '',
    volume_label TEXT,
    file_count INTEGER,
    total_bytes INTEGER,
    verify_after_burn INTEGER NOT NULL DEFAULT 1,
    verified_sha256 INTEGER,
    error_code TEXT,
    error_detail TEXT,
    artifact_path TEXT,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
"""


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def utc_iso(dt: Optional[datetime.datetime] = None) -> str:
    return (dt or utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hash_token(salt_hex: str, token: str) -> str:
    return hashlib.sha256(bytes.fromhex(salt_hex) + token.encode("utf-8")).hexdigest()


class Database:
    """Compact thread-safe SQLite WAL database (synchronous=FULL)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=FULL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(SCHEMA_SQL)
            cur.execute(
                "INSERT OR IGNORE INTO drive_meta (id, tray_change_epoch, needs_reinspection, updated_at) VALUES (1, 1, 0, ?)",
                (utc_iso(),),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def query_one(self, sql: str, params: Tuple[Any, ...] = ()) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def query_all(self, sql: str, params: Tuple[Any, ...] = ()) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    # --- Tokens ---

    def create_token(self, client_name: str, role: Role) -> Dict[str, Any]:
        client_id = f"cli_{uuid.uuid4().hex[:12]}"
        raw_token = f"obb_live_{secrets.token_urlsafe(32)}"
        salt = secrets.token_hex(16)
        token_hash = _hash_token(salt, raw_token)
        now = utc_iso()
        with self.transaction() as cur:
            cur.execute(
                """
                INSERT INTO clients (client_id, client_name, role, token_salt, token_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (client_id, client_name.strip(), role.value, salt, token_hash, now),
            )
        return {
            "client_id": client_id,
            "client_name": client_name.strip(),
            "role": role,
            "token": raw_token,
            "created_at": now,
        }

    def authenticate_token(self, raw_token: str) -> Optional[Dict[str, Any]]:
        if not raw_token or not raw_token.startswith("obb_live_"):
            return None
        for row in self.query_all("SELECT * FROM clients WHERE revoked_at IS NULL"):
            if hmac.compare_digest(_hash_token(row["token_salt"], raw_token), row["token_hash"]):
                now = utc_iso()
                with self.transaction() as cur:
                    cur.execute("UPDATE clients SET last_seen_at = ? WHERE client_id = ?", (now, row["client_id"]))
                row["last_seen_at"] = now
                return row
        return None

    def list_tokens(self) -> List[Dict[str, Any]]:
        return self.query_all(
            "SELECT client_id, client_name, role, created_at, last_seen_at, revoked_at FROM clients ORDER BY created_at DESC"
        )

    def revoke_token(self, client_id: str) -> bool:
        with self.transaction() as cur:
            cur.execute(
                "UPDATE clients SET revoked_at = ? WHERE client_id = ? AND revoked_at IS NULL",
                (utc_iso(), client_id),
            )
            return cur.rowcount > 0

    # --- Drive meta ---

    def get_drive_meta(self) -> Dict[str, Any]:
        row = self.query_one("SELECT * FROM drive_meta WHERE id = 1")
        assert row is not None
        return row

    def bump_tray_epoch(self) -> int:
        with self.transaction() as cur:
            cur.execute(
                "UPDATE drive_meta SET tray_change_epoch = tray_change_epoch + 1, updated_at = ? WHERE id = 1",
                (utc_iso(),),
            )
            row = cur.execute("SELECT tray_change_epoch FROM drive_meta WHERE id = 1").fetchone()
            return int(row["tray_change_epoch"])

    def set_needs_reinspection(self, flag: bool, reason: Optional[str] = None) -> None:
        with self.transaction() as cur:
            cur.execute(
                "UPDATE drive_meta SET needs_reinspection = ?, reinspection_reason = ?, updated_at = ? WHERE id = 1",
                (1 if flag else 0, reason if flag else None, utc_iso()),
            )
