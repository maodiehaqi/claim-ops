"""SQLite persistence layer for ClaimOps."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from claim_ops.config import DEFAULT_DB_PATH
from claim_ops.models import (
    CaseEvent,
    DisputeCase,
    DraftMessage,
    EvidenceItem,
    FollowupReminder,
    InterventionRecord,
    OrderCandidate,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Thread-safe SQLite database for ClaimOps cases, evidence, drafts, and idempotency."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.db_path: str | Path = ":memory:" if self._is_memory else Path(db_path)
        if not self._is_memory:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        if not self._is_memory:
            self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cases (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    data_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS candidates (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    selected INTEGER NOT NULL DEFAULT 0,
                    data_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_candidates_case_id
                    ON candidates(case_id);

                CREATE TABLE IF NOT EXISTS evidence (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    email_id TEXT NOT NULL,
                    date TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    UNIQUE(case_id, email_id)
                );
                CREATE INDEX IF NOT EXISTS idx_evidence_case_id
                    ON evidence(case_id);

                CREATE TABLE IF NOT EXISTS drafts (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    data_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_drafts_case_id
                    ON drafts(case_id);

                CREATE TABLE IF NOT EXISTS followups (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    due_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    data_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_followups_case_id
                    ON followups(case_id);

                CREATE TABLE IF NOT EXISTS interventions (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    resolved INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    data_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_interventions_case_id
                    ON interventions(case_id);

                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    data_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_case_id
                    ON events(case_id);

                CREATE TABLE IF NOT EXISTS processed_messages (
                    case_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    processed_at TEXT NOT NULL,
                    PRIMARY KEY (case_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS sent_idempotency (
                    idempotency_key TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'sent',
                    message_id TEXT NOT NULL DEFAULT '',
                    error_detail TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # Lightweight forward-compatible migration for existing DB files
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(sent_idempotency)").fetchall()
            }
            if "status" not in cols:
                self._conn.execute(
                    "ALTER TABLE sent_idempotency ADD COLUMN status TEXT NOT NULL DEFAULT 'sent'"
                )
            if "error_detail" not in cols:
                self._conn.execute(
                    "ALTER TABLE sent_idempotency ADD COLUMN error_detail TEXT NOT NULL DEFAULT ''"
                )
            if "updated_at" not in cols:
                self._conn.execute(
                    "ALTER TABLE sent_idempotency ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"
                )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Cases
    # ------------------------------------------------------------------

    def save_case(self, case: DisputeCase) -> DisputeCase:
        now = _utc_now()
        updates: dict[str, str] = {}
        if not case.created_at:
            updates["created_at"] = now
        if not case.updated_at:
            updates["updated_at"] = now
        stored = case.model_copy(update=updates) if updates else case
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cases (id, status, created_at, updated_at, data_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status = excluded.status,
                    updated_at = excluded.updated_at,
                    data_json = excluded.data_json
                """,
                (
                    stored.id,
                    stored.status.value,
                    stored.created_at,
                    stored.updated_at,
                    stored.model_dump_json(),
                ),
            )
            self._conn.commit()
        return stored

    def get_case(self, case_id: str) -> DisputeCase | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data_json FROM cases WHERE id = ?",
                (case_id,),
            ).fetchone()
        if row is None:
            return None
        return DisputeCase.model_validate_json(row["data_json"])

    def list_cases(self) -> list[DisputeCase]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data_json FROM cases ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        return [DisputeCase.model_validate_json(r["data_json"]) for r in rows]

    # ------------------------------------------------------------------
    # Order Candidates
    # ------------------------------------------------------------------

    def save_candidates(
        self, case_id: str, candidates: list[OrderCandidate]
    ) -> list[OrderCandidate]:
        stored_list: list[OrderCandidate] = []
        with self._lock:
            self._conn.execute("DELETE FROM candidates WHERE case_id = ?", (case_id,))
            for cand in candidates:
                item = (
                    cand
                    if cand.case_id == case_id
                    else cand.model_copy(update={"case_id": case_id})
                )
                self._conn.execute(
                    """
                    INSERT INTO candidates (id, case_id, selected, data_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        item.id,
                        case_id,
                        1 if item.selected else 0,
                        item.model_dump_json(),
                    ),
                )
                stored_list.append(item)
            self._conn.commit()
        return stored_list

    def get_candidates(self, case_id: str) -> list[OrderCandidate]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data_json FROM candidates WHERE case_id = ? ORDER BY rowid ASC",
                (case_id,),
            ).fetchall()
        return [OrderCandidate.model_validate_json(r["data_json"]) for r in rows]

    def select_candidate(self, case_id: str, candidate_id: str) -> OrderCandidate | None:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, data_json FROM candidates WHERE case_id = ? ORDER BY rowid ASC",
                (case_id,),
            ).fetchall()
            selected_item: OrderCandidate | None = None
            for row in rows:
                cand = OrderCandidate.model_validate_json(row["data_json"])
                is_target = cand.id == candidate_id
                if cand.selected != is_target:
                    cand = cand.model_copy(update={"selected": is_target})
                    self._conn.execute(
                        "UPDATE candidates SET selected = ?, data_json = ? WHERE id = ?",
                        (1 if is_target else 0, cand.model_dump_json(), cand.id),
                    )
                if is_target:
                    selected_item = cand
            self._conn.commit()
        return selected_item

    # ------------------------------------------------------------------
    # Evidence
    # ------------------------------------------------------------------

    def add_evidence(self, item: EvidenceItem) -> EvidenceItem:
        with self._lock:
            existing = self._conn.execute(
                "SELECT data_json FROM evidence WHERE case_id = ? AND email_id = ?",
                (item.case_id, item.email_id),
            ).fetchone()
            if existing is not None:
                return EvidenceItem.model_validate_json(existing["data_json"])

            self._conn.execute(
                """
                INSERT INTO evidence (id, case_id, email_id, date, data_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    item.id,
                    item.case_id,
                    item.email_id,
                    item.date,
                    item.model_dump_json(),
                ),
            )
            self._conn.commit()
        return item

    def get_evidence(self, case_id: str) -> list[EvidenceItem]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data_json FROM evidence WHERE case_id = ? ORDER BY date ASC, rowid ASC",
                (case_id,),
            ).fetchall()
        return [EvidenceItem.model_validate_json(r["data_json"]) for r in rows]

    # ------------------------------------------------------------------
    # Drafts
    # ------------------------------------------------------------------

    def save_draft(self, draft: DraftMessage) -> DraftMessage:
        stored = (
            draft
            if draft.created_at
            else draft.model_copy(update={"created_at": _utc_now()})
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO drafts (id, case_id, idempotency_key, status, created_at, data_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    idempotency_key = excluded.idempotency_key,
                    status = excluded.status,
                    data_json = excluded.data_json
                """,
                (
                    stored.id,
                    stored.case_id,
                    stored.idempotency_key,
                    stored.status,
                    stored.created_at,
                    stored.model_dump_json(),
                ),
            )
            self._conn.commit()
        return stored

    def get_draft(self, draft_id: str) -> DraftMessage | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data_json FROM drafts WHERE id = ?",
                (draft_id,),
            ).fetchone()
        if row is None:
            return None
        return DraftMessage.model_validate_json(row["data_json"])

    def list_drafts(self, case_id: str) -> list[DraftMessage]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data_json FROM drafts WHERE case_id = ? ORDER BY created_at ASC, rowid ASC",
                (case_id,),
            ).fetchall()
        return [DraftMessage.model_validate_json(r["data_json"]) for r in rows]

    # ------------------------------------------------------------------
    # Follow-ups
    # ------------------------------------------------------------------

    def save_followup(self, followup: FollowupReminder) -> FollowupReminder:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO followups (id, case_id, due_at, status, data_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    due_at = excluded.due_at,
                    status = excluded.status,
                    data_json = excluded.data_json
                """,
                (
                    followup.id,
                    followup.case_id,
                    followup.due_at,
                    followup.status,
                    followup.model_dump_json(),
                ),
            )
            self._conn.commit()
        return followup

    def get_followup(self, followup_id: str) -> FollowupReminder | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data_json FROM followups WHERE id = ?",
                (followup_id,),
            ).fetchone()
        if row is None:
            return None
        return FollowupReminder.model_validate_json(row["data_json"])

    def list_followups(self, case_id: str) -> list[FollowupReminder]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data_json FROM followups WHERE case_id = ? ORDER BY due_at ASC, rowid ASC",
                (case_id,),
            ).fetchall()
        return [FollowupReminder.model_validate_json(r["data_json"]) for r in rows]

    # ------------------------------------------------------------------
    # Interventions
    # ------------------------------------------------------------------

    def add_intervention(self, record: InterventionRecord) -> InterventionRecord:
        stored = (
            record
            if record.created_at
            else record.model_copy(update={"created_at": _utc_now()})
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO interventions (id, case_id, resolved, created_at, data_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    resolved = excluded.resolved,
                    data_json = excluded.data_json
                """,
                (
                    stored.id,
                    stored.case_id,
                    1 if stored.resolved else 0,
                    stored.created_at,
                    stored.model_dump_json(),
                ),
            )
            self._conn.commit()
        return stored

    def resolve_intervention(
        self, record_id: str, user_choice: str
    ) -> InterventionRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data_json FROM interventions WHERE id = ?",
                (record_id,),
            ).fetchone()
            if row is None:
                return None
            record = InterventionRecord.model_validate_json(row["data_json"])
            updated = record.model_copy(
                update={
                    "resolved": True,
                    "user_choice": user_choice,
                    "resolved_at": _utc_now(),
                }
            )
            self._conn.execute(
                "UPDATE interventions SET resolved = 1, data_json = ? WHERE id = ?",
                (updated.model_dump_json(), record_id),
            )
            self._conn.commit()
        return updated

    def list_interventions(self, case_id: str) -> list[InterventionRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data_json FROM interventions WHERE case_id = ? ORDER BY created_at ASC, rowid ASC",
                (case_id,),
            ).fetchall()
        return [InterventionRecord.model_validate_json(r["data_json"]) for r in rows]

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def add_event(self, event: CaseEvent) -> CaseEvent:
        stored = (
            event
            if event.created_at
            else event.model_copy(update={"created_at": _utc_now()})
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO events (id, case_id, created_at, data_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    data_json = excluded.data_json
                """,
                (
                    stored.id,
                    stored.case_id,
                    stored.created_at,
                    stored.model_dump_json(),
                ),
            )
            self._conn.commit()
        return stored

    def list_events(self, case_id: str) -> list[CaseEvent]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data_json FROM events WHERE case_id = ? ORDER BY created_at ASC, rowid ASC",
                (case_id,),
            ).fetchall()
        return [CaseEvent.model_validate_json(r["data_json"]) for r in rows]

    # ------------------------------------------------------------------
    # Message Processing & Send Idempotency
    # ------------------------------------------------------------------

    def is_message_processed(self, case_id: str, message_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM processed_messages WHERE case_id = ? AND message_id = ?",
                (case_id, message_id),
            ).fetchone()
        return row is not None

    def mark_message_processed(self, case_id: str, message_id: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages (case_id, message_id, processed_at)
                VALUES (?, ?, ?)
                """,
                (case_id, message_id, _utc_now()),
            )
            self._conn.commit()

    def reserve_send_key(self, idempotency_key: str) -> tuple[bool, dict]:
        """Atomically persist a 'reserved' outbox claim BEFORE calling external mail send.

        Uses SQLite PRIMARY KEY uniqueness with INSERT OR IGNORE so concurrent
        threads or processes cannot both acquire the same idempotency_key.
        Returns (True, record) if acquired, or (False, existing_record) if already claimed.
        """
        now = _utc_now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO sent_idempotency
                    (idempotency_key, status, message_id, error_detail, created_at, updated_at)
                VALUES (?, 'reserved', '', '', ?, ?)
                """,
                (idempotency_key, now, now),
            )
            self._conn.commit()
            acquired = cur.rowcount == 1
            row = self._conn.execute(
                """
                SELECT idempotency_key, status, message_id, error_detail, created_at, updated_at
                FROM sent_idempotency
                WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
        record = dict(row) if row is not None else {
            "idempotency_key": idempotency_key,
            "status": "reserved",
            "message_id": "",
            "error_detail": "",
            "created_at": now,
            "updated_at": now,
        }
        return acquired, record

    def finalize_send_key(self, idempotency_key: str, message_id: str) -> None:
        """Mark a reserved idempotency key as definitively 'sent' with its provider message_id."""
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sent_idempotency
                    (idempotency_key, status, message_id, error_detail, created_at, updated_at)
                VALUES (?, 'sent', ?, '', ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    status = 'sent',
                    message_id = excluded.message_id,
                    error_detail = '',
                    updated_at = excluded.updated_at
                """,
                (idempotency_key, message_id, now, now),
            )
            self._conn.commit()

    def mark_send_uncertain(
        self,
        idempotency_key: str,
        error_detail: str,
        message_id: str = "",
    ) -> None:
        """Mark an in-flight reservation as 'uncertain' so retries do NOT blindly re-send."""
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sent_idempotency
                    (idempotency_key, status, message_id, error_detail, created_at, updated_at)
                VALUES (?, 'uncertain', ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    status = 'uncertain',
                    message_id = CASE
                        WHEN excluded.message_id != '' THEN excluded.message_id
                        ELSE sent_idempotency.message_id
                    END,
                    error_detail = excluded.error_detail,
                    updated_at = excluded.updated_at
                """,
                (idempotency_key, message_id, error_detail, now, now),
            )
            self._conn.commit()

    def get_send_record(self, idempotency_key: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT idempotency_key, status, message_id, error_detail, created_at, updated_at
                FROM sent_idempotency
                WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def has_sent_key(self, idempotency_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM sent_idempotency WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return row is not None

    def record_sent_key(self, idempotency_key: str, message_id: str) -> None:
        self.finalize_send_key(idempotency_key, message_id)

    def get_sent_message_id(self, idempotency_key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT message_id FROM sent_idempotency WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None or not row["message_id"]:
            return None
        return row["message_id"]
