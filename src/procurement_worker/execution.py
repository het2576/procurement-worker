"""Action store, simulated AP system, idempotent executor (PRD §31).

``ACCEPT_FOR_PROCESSING`` marks an invoice as accepted for downstream processing in a
**simulated** AP system. Nothing here initiates a payment or calls a real external system.
Every attempt goes through the claim protocol (§31.4) keyed by the business identity of the
invoice (§31.2), so the same invoice can never be accepted twice.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from procurement_worker import approval
from procurement_worker.audit import SYSTEM_ACTOR, AuditEventType, NodeCall
from procurement_worker.db import iso, transaction, transient_safe
from procurement_worker.errors import APRejectedError, APTimeoutError
from procurement_worker.models import (
    ActionStatus,
    ActionType,
    ApprovalChoice,
    ApprovalStatus,
    ExecutionResult,
    Invoice,
)

if TYPE_CHECKING:
    from procurement_worker.state import WorkerContext, WorkflowState


def idempotency_key_for(
    invoice: Invoice, action_type: ActionType = ActionType.ACCEPT_FOR_PROCESSING
) -> str:
    """§31.2: from the business identity (supplier, invoice number), never the workflow id."""
    identity = f"{action_type.value}|{invoice.supplier_id}|{invoice.invoice_id}"
    return "akey_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


# ---- Action store (`actions`) --------------------------------------------------------------


@dataclass(frozen=True)
class ActionRecord:
    action_id: str
    idempotency_key: str
    workflow_id: str
    action_type: ActionType
    status: ActionStatus
    attempts: int
    request: dict[str, Any]
    result: dict[str, Any] | None
    last_error: str | None
    created_at: str
    updated_at: str

    @property
    def external_ref(self) -> str | None:
        return None if self.result is None else self.result.get("external_ref")


def _action(row: sqlite3.Row) -> ActionRecord:
    return ActionRecord(
        action_id=row["action_id"],
        idempotency_key=row["idempotency_key"],
        workflow_id=row["workflow_id"],
        action_type=ActionType(row["action_type"]),
        status=ActionStatus(row["status"]),
        attempts=int(row["attempts"]),
        request=json.loads(row["request_payload"]),
        result=json.loads(row["result_payload"]) if row["result_payload"] else None,
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class ActionStore:
    """The claim protocol's source of truth. One row per idempotency key."""

    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], datetime]) -> None:
        self.conn = conn
        self.clock = clock

    @transient_safe
    def claim(
        self,
        idempotency_key: str,
        workflow_id: str,
        action_type: ActionType,
        request: dict[str, Any],
    ) -> tuple[ActionRecord, bool]:
        """``INSERT OR IGNORE`` then ``SELECT``: the row, and whether this call created it."""
        now = iso(self.clock())
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO actions (action_id, idempotency_key, workflow_id, "
                "action_type, status, attempts, request_payload, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'PENDING', 0, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    idempotency_key,
                    workflow_id,
                    action_type.value,
                    json.dumps(request, sort_keys=True),
                    now,
                    now,
                ),
            )
            created = cur.rowcount == 1
            row = self.conn.execute(
                "SELECT * FROM actions WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        return _action(row), created

    @transient_safe
    def get_by_key(self, idempotency_key: str) -> ActionRecord | None:
        row = self.conn.execute(
            "SELECT * FROM actions WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        return _action(row) if row else None

    @transient_safe
    def get(self, action_id: str) -> ActionRecord | None:
        row = self.conn.execute(
            "SELECT * FROM actions WHERE action_id = ?", (action_id,)
        ).fetchone()
        return _action(row) if row else None

    @transient_safe
    def list_by_status(self, status: ActionStatus) -> list[ActionRecord]:
        rows = self.conn.execute(
            "SELECT * FROM actions WHERE status = ? ORDER BY created_at", (status.value,)
        ).fetchall()
        return [_action(r) for r in rows]

    def _update(self, action_id: str, sql: str, params: tuple[Any, ...]) -> ActionRecord:
        with transaction(self.conn):
            self.conn.execute(
                f"UPDATE actions SET {sql}, updated_at = ? WHERE action_id = ?",
                (*params, iso(self.clock()), action_id),
            )
            row = self.conn.execute(
                "SELECT * FROM actions WHERE action_id = ?", (action_id,)
            ).fetchone()
        if row is None:
            raise ValueError(f"unknown action {action_id}")
        return _action(row)

    @transient_safe
    def start_attempt(self, action_id: str) -> ActionRecord:
        return self._update(action_id, "attempts = attempts + 1", ())

    @transient_safe
    def mark_succeeded(self, action_id: str, external_ref: str) -> ActionRecord:
        return self._update(
            action_id,
            "status = 'SUCCEEDED', result_payload = ?, last_error = NULL",
            (json.dumps({"external_ref": external_ref}),),
        )

    @transient_safe
    def mark_failed(self, action_id: str, error: str) -> ActionRecord:
        return self._update(action_id, "status = 'FAILED', last_error = ?", (error[:300],))

    @transient_safe
    def mark_unknown(self, action_id: str, error: str) -> ActionRecord:
        return self._update(action_id, "status = 'UNKNOWN', last_error = ?", (error[:300],))


# ---- Simulated AP system (`simulated_ap_ledger`) ------------------------------------------


class FaultMode(StrEnum):
    """§31.5 fault injection for tests, the evaluation and the demo."""

    NONE = "NONE"
    FAIL_BEFORE_COMMIT = "FAIL_BEFORE_COMMIT"  # APRejectedError; nothing written
    TIMEOUT_BEFORE_COMMIT = "TIMEOUT_BEFORE_COMMIT"  # APTimeoutError; nothing written
    TIMEOUT_AFTER_COMMIT = "TIMEOUT_AFTER_COMMIT"  # row written, then APTimeoutError


class SimulatedAPSystem:
    """A stand-in for an AP system's "accept invoice" API. It never moves money.

    Idempotent on its side: a repeated key returns the existing reference and writes nothing.
    ``fault`` applies to the first ``fault_calls`` calls (all calls when ``None``).
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        clock: Callable[[], datetime],
        *,
        fault: FaultMode = FaultMode.NONE,
        fault_calls: int | None = None,
    ) -> None:
        self.conn = conn
        self.clock = clock
        self.fault = fault
        self.fault_calls = fault_calls
        self.calls = 0

    def set_fault(self, fault: FaultMode, *, first_calls: int | None = None) -> None:
        """Inject ``fault`` for the next ``first_calls`` calls (counted from now)."""
        self.fault = fault
        self.fault_calls = None if first_calls is None else self.calls + first_calls

    def _fault_active(self) -> FaultMode:
        if self.fault is FaultMode.NONE:
            return FaultMode.NONE
        if self.fault_calls is not None and self.calls > self.fault_calls:
            return FaultMode.NONE
        return self.fault

    @transient_safe
    def accept(
        self, idempotency_key: str, invoice_id: str, supplier_id: str, amount: str, currency: str
    ) -> str:
        self.calls += 1
        fault = self._fault_active()
        if fault is FaultMode.FAIL_BEFORE_COMMIT:
            raise APRejectedError("simulated AP rejected the request")
        if fault is FaultMode.TIMEOUT_BEFORE_COMMIT:
            raise APTimeoutError("simulated AP timed out before committing")
        with transaction(self.conn):
            existing = self.conn.execute(
                "SELECT external_ref FROM simulated_ap_ledger WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                return str(existing["external_ref"])
            external_ref = "AP-" + secrets.token_hex(6).upper()
            self.conn.execute(
                "INSERT INTO simulated_ap_ledger (external_ref, idempotency_key, invoice_id, "
                "supplier_id, amount, currency, accepted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    external_ref,
                    idempotency_key,
                    invoice_id,
                    supplier_id,
                    amount,
                    currency,
                    iso(self.clock()),
                ),
            )
        if fault is FaultMode.TIMEOUT_AFTER_COMMIT:
            raise APTimeoutError("simulated AP timed out after committing")
        return external_ref

    @transient_safe
    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM simulated_ap_ledger WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        return dict(row) if row else None

    @transient_safe
    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM simulated_ap_ledger").fetchone()[0])


# ---- §31.3 guard ---------------------------------------------------------------------------


def guard_violation(state: WorkflowState, ctx: WorkerContext) -> str | None:
    """Return why execution is NOT allowed, or ``None``. Checked first, every time."""
    decision = state.get("decision")
    # 1. an APPROVE decision and approval status APPROVED
    if decision is None:
        return "no decision in state"
    if decision.decision is not ApprovalChoice.APPROVE:
        return f"decision is {decision.decision}, not APPROVE"
    if state.get("approval_status") is not ApprovalStatus.APPROVED:
        return f"approval_status is {state.get('approval_status')}, not APPROVED"
    # 2. the decision belongs to this workflow
    if decision.workflow_id != state.get("workflow_id"):
        return "decision belongs to another workflow"
    # 3. the decision was recorded by the service (state can be forged; the table cannot)
    if ctx.decisions is None:
        return "no decision repository to verify the decision against"
    stored = ctx.decisions.get(decision.decision_id)
    if stored is None:
        return f"decision {decision.decision_id} is not in the decisions table"
    if stored != decision:
        return f"decision {decision.decision_id} differs from the recorded decision"
    # 4. the reviewer is still registered, active and permitted (the policy is re-run)
    result = state.get("reconciliation_result")
    if result is None:
        return "no reconciliation result in state"
    reviewer = ctx.reviewers.get_reviewer(decision.reviewer_id)
    if reviewer is None or not reviewer.active:
        return f"reviewer {decision.reviewer_id} is not an active registered reviewer"
    allowed = approval.allowed_decisions(result.status, ctx.rules)
    if reviewer.role not in allowed.get(ApprovalChoice.APPROVE, []):
        return f"role {reviewer.role} may not APPROVE a {result.status} case"
    # 5. the reconciliation status is approvable
    if result.status not in ctx.rules.review.approvable_statuses:
        return f"reconciliation status {result.status} is not approvable"
    return None


# ---- Executor --------------------------------------------------------------------------------


def _result(
    outcome: str, record: ActionRecord | None, *, error: str | None = None
) -> ExecutionResult:
    return ExecutionResult(
        outcome=outcome,  # type: ignore[arg-type]
        action_id=record.action_id if record else None,
        action_type=record.action_type if record else None,
        idempotency_key=record.idempotency_key if record else None,
        status=record.status if record else None,
        external_ref=record.external_ref if record else None,
        attempts=record.attempts if record else 0,
        error=error,
    )


class ActionExecutor:
    """§31.4 claim protocol. Call only after the guard (§31.3) has passed."""

    def __init__(self, store: ActionStore, ap: SimulatedAPSystem) -> None:
        self.store = store
        self.ap = ap

    def execute(
        self, state: WorkflowState, ctx: WorkerContext, *, call: NodeCall | None = None
    ) -> ExecutionResult:
        invoice = state.get("invoice")
        result = state.get("reconciliation_result")
        decision = state.get("decision")
        if invoice is None or result is None or decision is None:
            raise ValueError("execute needs invoice, reconciliation_result and decision")
        workflow_id = state["workflow_id"]
        correlation_id = state.get("correlation_id") or workflow_id
        key = idempotency_key_for(invoice)
        request = {
            "invoice_id": invoice.invoice_id,
            "supplier_id": invoice.supplier_id,
            "po_id": invoice.po_id,
            "po_version": result.po_version,
            "total_amount": str(invoice.total_amount),
            "currency": invoice.currency,
            "decision_id": decision.decision_id,
            "workflow_id": workflow_id,
        }

        def record(event: AuditEventType, payload: dict[str, Any], suffix: str | None) -> None:
            ctx.audit.record(
                workflow_id=workflow_id,
                event_type=event,
                actor=SYSTEM_ACTOR,
                payload=payload,
                correlation_id=correlation_id,
                dedupe_key=(call.key(suffix) if call and suffix else None),
            )

        row, created = self.store.claim(key, workflow_id, ActionType.ACCEPT_FOR_PROCESSING, request)
        if not created:
            if row.status is ActionStatus.SUCCEEDED:
                record(
                    AuditEventType.DUPLICATE_EXECUTION_PREVENTED,
                    {
                        "action_id": row.action_id,
                        "idempotency_key": key,
                        "external_ref": row.external_ref,
                        "claimed_by_workflow": row.workflow_id,
                    },
                    "duplicate_execution_prevented",
                )
                return _result("DUPLICATE_PREVENTED", row)
            if row.status in (ActionStatus.PENDING, ActionStatus.UNKNOWN):
                # A previous attempt may have reached the AP system: never call it blindly.
                row = self.store.mark_unknown(row.action_id, "previous attempt outcome unknown")
                record(
                    AuditEventType.ACTION_OUTCOME_UNKNOWN,
                    {"action_id": row.action_id, "reason": "found PENDING/UNKNOWN on claim"},
                    "action_outcome_unknown",
                )
                return _result("UNKNOWN", row, error=row.last_error)
            if row.attempts >= ctx.rules.execution.max_action_attempts:
                return _result("FAILED", row, error=row.last_error or "attempts exhausted")
            # FAILED with attempts left: only after an operator confirmed "not executed".

        row = self.store.start_attempt(row.action_id)
        record(
            AuditEventType.ACTION_REQUESTED,
            {
                "action_id": row.action_id,
                "action_type": row.action_type,
                "idempotency_key": key,
                "attempt": row.attempts,
                "request": request,
            },
            f"action_requested:{row.attempts}",
        )
        try:
            external_ref = self.ap.accept(
                key,
                invoice.invoice_id,
                invoice.supplier_id,
                str(invoice.total_amount),
                invoice.currency,
            )
        except APRejectedError as exc:
            row = self.store.mark_failed(row.action_id, f"AP rejected: {exc}")
            record(
                AuditEventType.ACTION_FAILED,
                {"action_id": row.action_id, "attempt": row.attempts, "error": str(exc)[:300]},
                f"action_failed:{row.attempts}",
            )
            return _result("FAILED", row, error=row.last_error)
        except APTimeoutError as exc:
            row = self.store.mark_unknown(row.action_id, f"AP timeout: {exc}")
            record(
                AuditEventType.ACTION_OUTCOME_UNKNOWN,
                {"action_id": row.action_id, "attempt": row.attempts, "error": str(exc)[:300]},
                f"action_outcome_unknown:{row.attempts}",
            )
            return _result("UNKNOWN", row, error=row.last_error)
        row = self.store.mark_succeeded(row.action_id, external_ref)
        record(
            AuditEventType.ACTION_SUCCEEDED,
            {"action_id": row.action_id, "attempt": row.attempts, "external_ref": external_ref},
            f"action_succeeded:{row.attempts}",
        )
        return _result("EXECUTED", row)
