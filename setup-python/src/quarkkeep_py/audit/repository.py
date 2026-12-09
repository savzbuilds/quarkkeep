"""SQLite WAL audit log repository matching the exact DDL in docs/ARCHITECTURE.md."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS tool_audit_log (
    call_id          TEXT PRIMARY KEY,
    trace_id         TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    turn_index       INTEGER NOT NULL,
    model_id         TEXT NOT NULL,
    tool_name        TEXT NOT NULL,
    arguments_json   TEXT NOT NULL,
    decision_action  TEXT NOT NULL,
    matched_rule_id  TEXT NOT NULL,
    decision_reason  TEXT,
    execution_status TEXT NOT NULL,
    evaluation_ms    REAL NOT NULL,
    duration_ms      REAL NOT NULL,
    created_at_utc   TEXT NOT NULL
)
"""

CREATE_INDEX_TRACE_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_audit_trace ON tool_audit_log (trace_id)"
)
CREATE_INDEX_CREATED_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_audit_created ON tool_audit_log (created_at_utc)"
)

INSERT_SQL = """
INSERT OR REPLACE INTO tool_audit_log (
    call_id, trace_id, session_id, turn_index, model_id,
    tool_name, arguments_json, decision_action, matched_rule_id,
    decision_reason, execution_status, evaluation_ms, duration_ms,
    created_at_utc
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


@dataclass(frozen=True)
class AuditRecord:
    call_id: str
    trace_id: str
    session_id: str
    turn_index: int
    model_id: str
    tool_name: str
    arguments_json: str
    decision_action: str
    matched_rule_id: str
    decision_reason: str | None
    execution_status: str
    evaluation_ms: float
    duration_ms: float
    created_at_utc: str


class AuditRepository:
    """Thread-safe stdlib sqlite3 repository configured in WAL mode."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = str(db_path)
        self._lock = threading.Lock()
        self.journal_mode = "unknown"

        if self._db_path != ":memory:":
            Path(self._db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute("PRAGMA journal_mode=WAL").fetchone()
            if row:
                self.journal_mode = str(row[0])
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute(CREATE_TABLE_SQL)
            cur.execute(CREATE_INDEX_TRACE_SQL)
            cur.execute(CREATE_INDEX_CREATED_SQL)
            self._conn.commit()

    def record(self, rec: AuditRecord) -> None:
        with self._lock:
            self._conn.execute(
                INSERT_SQL,
                (
                    rec.call_id,
                    rec.trace_id,
                    rec.session_id,
                    rec.turn_index,
                    rec.model_id,
                    rec.tool_name,
                    rec.arguments_json,
                    rec.decision_action,
                    rec.matched_rule_id,
                    rec.decision_reason,
                    rec.execution_status,
                    rec.evaluation_ms,
                    rec.duration_ms,
                    rec.created_at_utc,
                ),
            )
            self._conn.commit()

    def find_by_call_id(self, call_id: str) -> AuditRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT call_id, trace_id, session_id, turn_index, model_id,
                       tool_name, arguments_json, decision_action, matched_rule_id,
                       decision_reason, execution_status, evaluation_ms, duration_ms,
                       created_at_utc
                FROM tool_audit_log
                WHERE call_id = ?
                """,
                (call_id,),
            ).fetchone()
        if row is None:
            return None
        return AuditRecord(*row)

    def count_all(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM tool_audit_log").fetchone()
            return int(row[0]) if row else 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()
