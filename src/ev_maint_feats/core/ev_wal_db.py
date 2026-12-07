"""SQLite WAL connection manager, optimistic transaction wrapper, and atomic JSON I/O."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_WAL_TIMEOUT_MS = 5000

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS ev_view_versions (
    view_name TEXT NOT NULL,
    version_tag TEXT NOT NULL,
    revision INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    scale_mode TEXT NOT NULL,
    soh_bin_edges_json TEXT NOT NULL,
    dcir_unit TEXT NOT NULL,
    fast_charge_unit TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (view_name, version_tag)
);

CREATE TABLE IF NOT EXISTS ev_view_revision_head (
    view_name TEXT PRIMARY KEY,
    current_revision INTEGER NOT NULL,
    active_version_tag TEXT NOT NULL,
    active_config_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ev_view_audit (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    view_name TEXT NOT NULL,
    action TEXT NOT NULL,
    from_version TEXT,
    to_version TEXT NOT NULL,
    from_revision INTEGER NOT NULL,
    to_revision INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ev_feature_receipts (
    receipt_id TEXT PRIMARY KEY,
    fleet_id TEXT NOT NULL,
    vehicle_id TEXT NOT NULL,
    view_version TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    coldstart_fallback_used INTEGER NOT NULL,
    coldstart_tier TEXT NOT NULL,
    welford_count INTEGER NOT NULL,
    leaked_future_count INTEGER NOT NULL,
    urgency_score REAL NOT NULL,
    vector_digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ev_receipts_created
    ON ev_feature_receipts (created_at DESC, receipt_id DESC);

CREATE INDEX IF NOT EXISTS idx_ev_receipts_fleet
    ON ev_feature_receipts (fleet_id, created_at DESC);
"""


def resolve_db_path(explicit_path: str | Path | None = None) -> Path:
    """Resolve SQLite database path from argument, EV_DB_PATH env, or local var fallback."""
    if explicit_path is not None:
        return Path(explicit_path)
    env_val = os.environ.get("EV_DB_PATH", "").strip()
    if env_val:
        return Path(env_val)
    return Path("var/ev_maint_feats.db")


def canonical_sha256(payload: Any) -> str:
    """Compute deterministic SHA-256 digest of a JSON-serializable payload."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """Atomically write JSON to target_path using same-directory tempfile and os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest


class EvWalDatabase:
    """Thread-safe SQLite WAL database helper with BEGIN IMMEDIATE support."""

    def __init__(self, db_path: str | Path | None = None, busy_timeout_ms: int = DEFAULT_WAL_TIMEOUT_MS) -> None:
        self.db_path = resolve_db_path(db_path)
        self.busy_timeout_ms = max(500, int(busy_timeout_ms))
        self._lock = threading.RLock()
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        """Open a SQLite connection configured with WAL journal mode and busy timeout."""
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms};")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self.connect()
            try:
                conn.executescript(SCHEMA_DDL)
            finally:
                conn.close()

    @contextmanager
    def immediate_tx(self) -> Iterator[sqlite3.Connection]:
        """Execute statements inside an explicit BEGIN IMMEDIATE write transaction."""
        with self._lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        """Yield a read-only style connection for queries."""
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def journal_mode(self) -> str:
        """Inspect active SQLite journal mode."""
        with self.read_conn() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]) if row else "unknown"
