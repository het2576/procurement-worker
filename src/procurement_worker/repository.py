"""PO repository (JSON files) + SQLite repositories (intakes, workflows, decisions).

The PO repository returns an explicit not-found result and records the exact record and
version used (FR-03). It never infers a PO from the supplier or any other field.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from procurement_worker.audit import SYSTEM_ACTOR, AuditEventType, AuditLog
from procurement_worker.db import from_iso, iso, transaction, transient_safe
from procurement_worker.errors import (
    DecisionConflictError,
    DuplicatePORecordError,
    MalformedPayloadError,
    TransientRepositoryError,
)
from procurement_worker.ingestion import load_json_file
from procurement_worker.models import (
    ApprovalChoice,
    ApprovalDecision,
    DataCorrection,
    POLookup,
    WorkflowStatus,
)

# ---------------------------------------------------------------------------------
# Purchase orders
# ---------------------------------------------------------------------------------


def normalise_po_id(po_id: str) -> str:
    return po_id.strip().upper()


class PurchaseOrderRepository(Protocol):
    def get(self, po_id: str) -> POLookup: ...


@dataclass(frozen=True)
class _PORecord:
    raw: dict[str, Any]
    source: str
    version: int | None


def _int_version(raw: dict[str, Any]) -> int | None:
    v = raw.get("version")
    return v if isinstance(v, int) and not isinstance(v, bool) else None


class JsonFilePORepository:
    """POs from ``*.json`` files, indexed by the normalised ``po_id`` found inside each file."""

    def __init__(self, directory: str | Path, *, source_root: str | Path | None = None) -> None:
        self.directory = Path(directory)
        self._source_root = Path(source_root) if source_root is not None else Path.cwd()
        self._index: dict[str, _PORecord] = {}
        self.load_warnings: list[str] = []
        self.reload()

    def _source_name(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self._source_root.resolve()).as_posix()
        except ValueError:
            return path.as_posix()

    def reload(self) -> None:
        """Re-read the directory (e.g. after a PO amendment)."""
        index: dict[str, _PORecord] = {}
        warnings: list[str] = []
        for path in sorted(self.directory.glob("*.json")):
            try:
                raw = load_json_file(path)
            except (MalformedPayloadError, OSError) as exc:
                warnings.append(f"{path.name}: unreadable ({exc})")
                continue
            po_id = raw.get("po_id")
            if not isinstance(po_id, str) or not po_id.strip():
                warnings.append(f"{path.name}: po_id missing or not a string; skipped")
                continue
            key = normalise_po_id(po_id)
            record = _PORecord(raw=raw, source=self._source_name(path), version=_int_version(raw))
            existing = index.get(key)
            if existing is None:
                index[key] = record
                continue
            new_v, old_v = record.version or 0, existing.version or 0
            if new_v == old_v:
                raise DuplicatePORecordError(
                    f"{key}: {existing.source} and {record.source} have the same version {new_v}"
                )
            if new_v > old_v:
                index[key] = record
        self._index = index
        self.load_warnings = warnings

    def get(self, po_id: str) -> POLookup:
        key = normalise_po_id(po_id)
        record = self._index.get(key)
        if record is None:
            return POLookup(found=False, po_id=key, raw=None, source=None, version=None)
        return POLookup(
            found=True,
            po_id=key,
            raw=copy.deepcopy(record.raw),
            source=record.source,
            version=record.version,
        )


@dataclass
class FlakyPORepository:
    """Test double: raises ``error`` for the first ``failures`` calls, then delegates."""

    inner: PurchaseOrderRepository
    failures: int
    error: type[Exception] = TransientRepositoryError
    calls: int = field(default=0)

    def get(self, po_id: str) -> POLookup:
        self.calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise self.error(f"simulated PO repository failure (call {self.calls})")
        return self.inner.get(po_id)

    def reload(self) -> None:
        reload = getattr(self.inner, "reload", None)
        if callable(reload):
            reload()


# ---------------------------------------------------------------------------------
# SQLite repositories (intakes, workflows, decisions) — PRD §28
# ---------------------------------------------------------------------------------

AWAITING_STATUSES = frozenset({WorkflowStatus.AWAITING_REVIEW, WorkflowStatus.AWAITING_INFORMATION})
CASE_FIELDS = frozenset(
    {"reconciliation_status", "supplier_id", "invoice_id", "po_id", "last_error", "escalated"}
)


@dataclass(frozen=True)
class IntakeRecord:
    intake_id: str
    workflow_id: str
    payload_sha256: str
    raw_payload: str
    correlation_id: str
    received_at: str


@dataclass(frozen=True)
class WorkflowRecord:
    workflow_id: str
    intake_id: str
    status: WorkflowStatus
    reconciliation_status: str | None
    supplier_id: str | None
    invoice_id: str | None
    po_id: str | None
    awaiting_since: str | None
    escalated: bool
    last_error: str | None
    created_at: str
    updated_at: str


def _workflow(row: sqlite3.Row) -> WorkflowRecord:
    return WorkflowRecord(
        workflow_id=row["workflow_id"],
        intake_id=row["intake_id"],
        status=WorkflowStatus(row["status"]),
        reconciliation_status=row["reconciliation_status"],
        supplier_id=row["supplier_id"],
        invoice_id=row["invoice_id"],
        po_id=row["po_id"],
        awaiting_since=row["awaiting_since"],
        escalated=bool(row["escalated"]),
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class IntakeRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @transient_safe
    def insert_or_get(
        self,
        intake_id: str,
        workflow_id: str,
        payload_sha256: str,
        raw_payload_json: str,
        correlation_id: str,
        received_at: datetime,
    ) -> tuple[IntakeRecord, bool]:
        """Insert the intake if new; otherwise return the stored row and ``created=False``."""
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO intakes (intake_id, workflow_id, payload_sha256, "
                "raw_payload, correlation_id, received_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    intake_id,
                    workflow_id,
                    payload_sha256,
                    raw_payload_json,
                    correlation_id,
                    iso(received_at),
                ),
            )
            created = cur.rowcount == 1
            row = self.conn.execute(
                "SELECT * FROM intakes WHERE intake_id = ?", (intake_id,)
            ).fetchone()
        return IntakeRecord(**dict(row)), created

    @transient_safe
    def get(self, intake_id: str) -> IntakeRecord | None:
        row = self.conn.execute(
            "SELECT * FROM intakes WHERE intake_id = ?", (intake_id,)
        ).fetchone()
        return IntakeRecord(**dict(row)) if row else None

    @transient_safe
    def get_by_workflow(self, workflow_id: str) -> IntakeRecord | None:
        row = self.conn.execute(
            "SELECT * FROM intakes WHERE workflow_id = ?", (workflow_id,)
        ).fetchone()
        return IntakeRecord(**dict(row)) if row else None


class WorkflowRepository:
    """The ``workflows`` table: status, case fields and audited state transitions."""

    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], datetime]) -> None:
        self.conn = conn
        self.clock = clock

    @transient_safe
    def create(
        self, workflow_id: str, intake_id: str, status: WorkflowStatus = WorkflowStatus.RECEIVED
    ) -> bool:
        now = iso(self.clock())
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO workflows (workflow_id, intake_id, status, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?)",
                (workflow_id, intake_id, status.value, now, now),
            )
        return cur.rowcount == 1

    @transient_safe
    def get(self, workflow_id: str) -> WorkflowRecord | None:
        row = self.conn.execute(
            "SELECT * FROM workflows WHERE workflow_id = ?", (workflow_id,)
        ).fetchone()
        return _workflow(row) if row else None

    def _write_status(self, workflow_id: str, new_status: WorkflowStatus) -> None:
        now = iso(self.clock())
        if new_status in AWAITING_STATUSES:
            self.conn.execute(
                "UPDATE workflows SET status = ?, updated_at = ?, awaiting_since = ?, "
                "escalated = 0 WHERE workflow_id = ?",
                (new_status.value, now, now, workflow_id),
            )
        else:
            self.conn.execute(
                "UPDATE workflows SET status = ?, updated_at = ?, awaiting_since = NULL "
                "WHERE workflow_id = ?",
                (new_status.value, now, workflow_id),
            )

    @transient_safe
    def set_status(
        self,
        workflow_id: str,
        new_status: WorkflowStatus,
        *,
        reason: str,
        audit: AuditLog,
        correlation_id: str,
        dedupe_key: str | None,
        actor: str = SYSTEM_ACTOR,
    ) -> None:
        """Set the status and record ``state_transition`` (atomic when audit shares the DB)."""
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT status FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown workflow {workflow_id}")
            old = WorkflowStatus(row["status"])
            if old is new_status:
                return
            self._write_status(workflow_id, new_status)
            audit.record(
                workflow_id=workflow_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor=actor,
                payload={"from": old.value, "to": new_status.value, "reason": reason},
                correlation_id=correlation_id,
                dedupe_key=dedupe_key,
            )

    @transient_safe
    def compare_and_set_status(
        self,
        workflow_id: str,
        expected: WorkflowStatus,
        new: WorkflowStatus,
        *,
        audit: AuditLog | None = None,
        reason: str = "",
        correlation_id: str | None = None,
        actor: str = SYSTEM_ACTOR,
    ) -> bool:
        """Single ``UPDATE … WHERE status = ?``: only one concurrent caller can win."""
        with transaction(self.conn):
            now = iso(self.clock())
            cur = self.conn.execute(
                "UPDATE workflows SET status = ?, updated_at = ?, awaiting_since = CASE WHEN ? "
                "THEN ? ELSE NULL END WHERE workflow_id = ? AND status = ?",
                (new.value, now, int(new in AWAITING_STATUSES), now, workflow_id, expected.value),
            )
            won = cur.rowcount == 1
            if won and audit is not None:
                audit.record(
                    workflow_id=workflow_id,
                    event_type=AuditEventType.STATE_TRANSITION,
                    actor=actor,
                    payload={"from": expected.value, "to": new.value, "reason": reason},
                    correlation_id=correlation_id or workflow_id,
                    dedupe_key=None,
                )
        return won

    @transient_safe
    def find_by_status(
        self, statuses: Iterable[WorkflowStatus], older_than: datetime | None = None
    ) -> list[WorkflowRecord]:
        values = [s.value for s in statuses]
        if not values:
            return []
        sql = f"SELECT * FROM workflows WHERE status IN ({','.join('?' * len(values))})"
        params: list[Any] = list(values)
        if older_than is not None:
            sql += " AND updated_at < ?"
            params.append(iso(older_than))
        sql += " ORDER BY created_at, workflow_id"
        return [_workflow(r) for r in self.conn.execute(sql, params).fetchall()]

    @transient_safe
    def list_workflows(
        self, status: WorkflowStatus | None = None, escalated: bool | None = None
    ) -> list[WorkflowRecord]:
        sql = "SELECT * FROM workflows WHERE 1 = 1"
        params: list[Any] = []
        if status is not None:
            sql += " AND status = ?"
            params.append(status.value)
        if escalated is not None:
            sql += " AND escalated = ?"
            params.append(int(escalated))
        sql += " ORDER BY created_at, workflow_id"
        return [_workflow(r) for r in self.conn.execute(sql, params).fetchall()]

    @transient_safe
    def escalate(self, workflow_id: str, awaiting_since: str) -> bool:
        """Set ``escalated = 1`` only if still paused since ``awaiting_since`` and not escalated.

        A decision submitted meanwhile changes the status, so it is never escalated afterwards.
        """
        with transaction(self.conn):
            cur = self.conn.execute(
                "UPDATE workflows SET escalated = 1, updated_at = ? WHERE workflow_id = ? "
                "AND awaiting_since = ? AND escalated = 0 AND status IN (?, ?)",
                (
                    iso(self.clock()),
                    workflow_id,
                    awaiting_since,
                    WorkflowStatus.AWAITING_REVIEW.value,
                    WorkflowStatus.AWAITING_INFORMATION.value,
                ),
            )
        return cur.rowcount == 1

    @transient_safe
    def find_other_workflows_for_invoice(
        self, supplier_id: str, invoice_id: str, exclude_workflow_id: str | None = None
    ) -> list[str]:
        """R-12: other non-INVALID workflows for the same supplier + invoice number."""
        rows = self.conn.execute(
            "SELECT workflow_id FROM workflows WHERE supplier_id = ? AND invoice_id = ? "
            "AND workflow_id != ? AND status != ? ORDER BY created_at, workflow_id",
            (supplier_id, invoice_id, exclude_workflow_id or "", WorkflowStatus.INVALID.value),
        ).fetchall()
        return [r["workflow_id"] for r in rows]

    @transient_safe
    def update_case_fields(self, workflow_id: str, **fields: Any) -> None:
        unknown = set(fields) - CASE_FIELDS
        if unknown:
            raise ValueError(f"not case fields: {sorted(unknown)}")
        if not fields:
            return
        values = [
            int(v) if k == "escalated" else (v.value if isinstance(v, Enum) else v)
            for k, v in fields.items()
        ]
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with transaction(self.conn):
            self.conn.execute(
                f"UPDATE workflows SET {assignments}, updated_at = ? WHERE workflow_id = ?",
                [*values, iso(self.clock()), workflow_id],
            )


class DecisionRepository:
    """The append-only ``decisions`` table. There is no update or delete method."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @transient_safe
    def append(self, decision: ApprovalDecision) -> None:
        corrections = json.dumps([c.model_dump(mode="json") for c in decision.corrections])
        try:
            with transaction(self.conn):
                self.conn.execute(
                    "INSERT INTO decisions (decision_id, workflow_id, review_cycle, reviewer_id, "
                    "decision, reason, corrections, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        decision.decision_id,
                        decision.workflow_id,
                        decision.review_cycle,
                        decision.reviewer_id,
                        decision.decision.value,
                        decision.reason,
                        corrections,
                        iso(decision.created_at),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            if "UNIQUE" in str(exc):
                raise DecisionConflictError(
                    f"workflow {decision.workflow_id} already has a decision for review cycle "
                    f"{decision.review_cycle}"
                ) from None
            raise

    @staticmethod
    def _decision(row: sqlite3.Row) -> ApprovalDecision:
        return ApprovalDecision(
            decision_id=row["decision_id"],
            workflow_id=row["workflow_id"],
            review_cycle=row["review_cycle"],
            reviewer_id=row["reviewer_id"],
            decision=ApprovalChoice(row["decision"]),
            reason=row["reason"],
            corrections=[DataCorrection.model_validate(c) for c in json.loads(row["corrections"])],
            created_at=from_iso(row["created_at"]),
        )

    @transient_safe
    def get(self, decision_id: str) -> ApprovalDecision | None:
        row = self.conn.execute(
            "SELECT * FROM decisions WHERE decision_id = ?", (decision_id,)
        ).fetchone()
        return self._decision(row) if row else None

    @transient_safe
    def list_for_workflow(self, workflow_id: str) -> list[ApprovalDecision]:
        rows = self.conn.execute(
            "SELECT * FROM decisions WHERE workflow_id = ? ORDER BY review_cycle", (workflow_id,)
        ).fetchall()
        return [self._decision(r) for r in rows]
