"""SQLite WAL approval-ticket repository matching contracts/approvals.schema.yaml.

Milestone 3 turns the policy engine's ``require_approval`` outcome from a dead-end
denial into a durable ticket an operator can decide later. This module owns the
``tool_approvals`` half of that: it lives in the *same* WAL-mode database file as
:class:`~quarkkeep_py.audit.repository.AuditRepository` so a review performed here
is visible to the Quarkus stack without any extra wiring.

Design notes:

* **Same file, own connection.** ``tool_audit_log`` and ``tool_approvals`` are
  written through two independent connections to one database. SQLite WAL allows
  one writer at a time, and both repositories serialise their own writes behind a
  :class:`threading.Lock`, so the two writers simply take turns.
* **Blocking calls, non-blocking loop.** Every method is plain stdlib ``sqlite3``
  and therefore blocking; async callers must wrap them in
  :func:`asyncio.to_thread`, exactly as they do for ``AuditRepository``.
* **Compare-and-swap decisions.** :meth:`ApprovalRepository.decide` performs its
  transition as a single ``UPDATE ... WHERE status = 'pending'`` and inspects
  ``rowcount``, so two concurrent reviewers can never both win the ticket.
* **Reads return ``None``, mutations raise.** Lookups are total functions that
  report absence with ``None``; :meth:`decide` raises
  :class:`ApprovalNotFoundError` / :class:`ApprovalConflictError` because a
  missing or already-decided ticket is an exceptional operator action, not a
  value to be inspected.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Literal
from uuid import uuid4

ApprovalStatus = Literal["pending", "approved", "rejected"]

STATUS_PENDING: ApprovalStatus = "pending"
STATUS_APPROVED: ApprovalStatus = "approved"
STATUS_REJECTED: ApprovalStatus = "rejected"

#: Statuses a ticket can never leave. Used to reject a second decision with 409.
TERMINAL_STATUSES = frozenset({STATUS_APPROVED, STATUS_REJECTED})

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS tool_approvals (
    approval_id      TEXT PRIMARY KEY,
    call_id          TEXT NOT NULL,
    trace_id         TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    tool_name        TEXT NOT NULL,
    arguments_json   TEXT NOT NULL,
    matched_rule_id  TEXT NOT NULL,
    reason           TEXT,
    status           TEXT NOT NULL, -- pending | approved | rejected
    reviewer         TEXT,
    review_reason    TEXT,
    created_at_utc   TEXT NOT NULL,
    reviewed_at_utc  TEXT
)
"""

CREATE_INDEX_STATUS_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_approvals_status ON tool_approvals (status, created_at_utc)"
)

INSERT_SQL = """
INSERT INTO tool_approvals (
    approval_id, call_id, trace_id, session_id, tool_name, arguments_json,
    matched_rule_id, reason, status, reviewer, review_reason,
    created_at_utc, reviewed_at_utc
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL)
"""

#: Newest first, so an operator console pages through the freshest holds first.
SELECT_LIST_SQL = """
SELECT approval_id, call_id, trace_id, session_id, tool_name, arguments_json,
       matched_rule_id, reason, status, reviewer, review_reason,
       created_at_utc, reviewed_at_utc
FROM tool_approvals
{where}
ORDER BY created_at_utc DESC, rowid DESC
"""

SELECT_BY_ID_SQL = """
SELECT approval_id, call_id, trace_id, session_id, tool_name, arguments_json,
       matched_rule_id, reason, status, reviewer, review_reason,
       created_at_utc, reviewed_at_utc
FROM tool_approvals
WHERE approval_id = ?
"""

#: Compare-and-swap: the ``status = 'pending'`` guard is what makes a double
#: decision impossible instead of merely unlikely.
DECIDE_SQL = """
UPDATE tool_approvals
SET status = ?, reviewer = ?, review_reason = ?, reviewed_at_utc = ?
WHERE approval_id = ? AND status = 'pending'
"""


class ApprovalNotFoundError(LookupError):
    """Raised when a decision targets an ``approval_id`` that does not exist."""

    def __init__(self, approval_id: str) -> None:
        super().__init__(f"Unknown approval_id: {approval_id}")
        self.approval_id = approval_id


class ApprovalConflictError(Exception):
    """Raised when a decision targets a ticket that is already decided."""

    def __init__(self, approval_id: str, current_status: str) -> None:
        super().__init__(f"Approval {approval_id} is already {current_status}.")
        self.approval_id = approval_id
        self.current_status = current_status


def utc_now_rfc3339() -> str:
    """Current UTC time as an RFC 3339 timestamp with a trailing ``Z``."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def canonical_arguments_json(arguments: dict[str, Any] | None) -> str:
    """Serialize tool arguments deterministically, as stored in ``arguments_json``."""
    return json.dumps(arguments or {}, separators=(",", ":"), sort_keys=True)


def decode_arguments(arguments_json: str) -> dict[str, Any]:
    """Decode a stored ``arguments_json`` value for the REST surface.

    Every writer in this codebase produces the value with :func:`canonical_arguments_json`,
    so the fallback is unreachable in practice; it exists so a hand-edited database
    degrades to an empty argument set instead of a 500 on the review endpoints.
    """
    try:
        parsed = json.loads(arguments_json)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass(frozen=True)
class ApprovalRecord:
    """One row of ``tool_approvals``, field-for-field as stored."""

    approval_id: str
    call_id: str
    trace_id: str
    session_id: str
    tool_name: str
    arguments_json: str
    matched_rule_id: str
    reason: str | None
    status: str
    reviewer: str | None
    review_reason: str | None
    created_at_utc: str
    reviewed_at_utc: str | None


def _row_to_record(row: sqlite3.Row) -> ApprovalRecord:
    return ApprovalRecord(*tuple(row))


class ApprovalRepository:
    """Thread-safe stdlib sqlite3 repository for ``tool_approvals`` in WAL mode."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = str(db_path)
        self._lock = threading.Lock()
        self.journal_mode = "unknown"

        if self._db_path != ":memory:":
            Path(self._db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute("PRAGMA journal_mode=WAL").fetchone()
            if row:
                self.journal_mode = str(row[0])
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute(CREATE_TABLE_SQL)
            cur.execute(CREATE_INDEX_STATUS_SQL)
            self._conn.commit()

    def create_pending(
        self,
        *,
        call_id: str,
        trace_id: str,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None,
        matched_rule_id: str,
        reason: str | None,
    ) -> ApprovalRecord:
        """Insert a fresh ``pending`` ticket and return it with its new ``approval_id``.

        The identifier is generated here rather than by callers so that every
        stack mints UUID4 tickets the same way and no caller can collide with an
        existing primary key.
        """
        record = ApprovalRecord(
            approval_id=str(uuid4()),
            call_id=call_id,
            trace_id=trace_id,
            session_id=session_id,
            tool_name=tool_name,
            arguments_json=canonical_arguments_json(arguments),
            matched_rule_id=matched_rule_id,
            reason=reason,
            status=STATUS_PENDING,
            reviewer=None,
            review_reason=None,
            created_at_utc=utc_now_rfc3339(),
            reviewed_at_utc=None,
        )
        with self._lock:
            self._conn.execute(
                INSERT_SQL,
                (
                    record.approval_id,
                    record.call_id,
                    record.trace_id,
                    record.session_id,
                    record.tool_name,
                    record.arguments_json,
                    record.matched_rule_id,
                    record.reason,
                    record.status,
                    record.created_at_utc,
                ),
            )
            self._conn.commit()
        return record

    def list(self, status: ApprovalStatus | None = None) -> list[ApprovalRecord]:
        """Return tickets newest-first, optionally filtered by ``status``."""
        where = "WHERE status = ?" if status is not None else ""
        query = SELECT_LIST_SQL.format(where=where)
        params: tuple[Any, ...] = (status,) if status is not None else ()
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [_row_to_record(row) for row in rows]

    def find(self, approval_id: str) -> ApprovalRecord | None:
        """Return one ticket, or ``None`` when no such ``approval_id`` exists."""
        with self._lock:
            row = self._conn.execute(SELECT_BY_ID_SQL, (approval_id,)).fetchone()
        return None if row is None else _row_to_record(row)

    def decide(
        self,
        approval_id: str,
        *,
        status: ApprovalStatus,
        reviewer: str,
        review_reason: str | None = None,
    ) -> ApprovalRecord:
        """Move a ``pending`` ticket to ``status`` and return the updated record.

        Raises :class:`ApprovalNotFoundError` when the ticket does not exist and
        :class:`ApprovalConflictError` when it has already been decided; the
        existing decision is never overwritten in that second case.
        """
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"An approval ticket can only be decided as approved or rejected, got {status!r}.")

        reviewed_at = utc_now_rfc3339()
        with self._lock:
            cur = self._conn.execute(
                DECIDE_SQL,
                (status, reviewer, review_reason, reviewed_at, approval_id),
            )
            self._conn.commit()
            if cur.rowcount == 1:
                updated = self._conn.execute(SELECT_BY_ID_SQL, (approval_id,)).fetchone()
                if updated is not None:
                    return _row_to_record(updated)

            # The swap lost: distinguish "gone" from "already decided" by re-reading.
            current = self._conn.execute(SELECT_BY_ID_SQL, (approval_id,)).fetchone()
        if current is None:
            raise ApprovalNotFoundError(approval_id)
        raise ApprovalConflictError(approval_id, str(current["status"]))

    def close(self) -> None:
        with self._lock:
            self._conn.close()
