"""AuditLog protocol, in-memory + SQLite implementations, @audited_node.

Audit events are append-only: the protocol deliberately has no update or delete method.
Replayed nodes do not duplicate events because dedupe keys are built from LangGraph's
``runtime.execution_info.task_id``, which is stable across retries, resumes and restarts
(PRD §35 note 4). Failures are recorded on every attempt (no dedupe key).
"""

from __future__ import annotations

import functools
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from langgraph.errors import GraphBubbleUp
from pydantic import BaseModel

from procurement_worker.db import from_iso, iso, transaction, transient_safe
from procurement_worker.models import StrictModel

if TYPE_CHECKING:
    from langgraph.runtime import Runtime

    from procurement_worker.state import WorkerContext, WorkflowState

SYSTEM_ACTOR = "system:digital-worker"
LLM_ACTOR = "system:llm"
MAX_STRING = 500
MAX_ERROR_MESSAGE = 300
SECRET_KEY_MARKERS = ("api_key", "apikey", "token", "password", "authorization", "secret")


class AuditEventType(StrEnum):
    WORKFLOW_STARTED = "workflow_started"
    DUPLICATE_INTAKE_IGNORED = "duplicate_intake_ignored"
    INTAKE_CONFLICT_REJECTED = "intake_conflict_rejected"
    STATE_TRANSITION = "state_transition"
    NODE_STARTED = "node_started"
    NODE_COMPLETED = "node_completed"
    NODE_FAILED = "node_failed"
    INVOICE_VALIDATED = "invoice_validated"
    INVOICE_VALIDATION_FAILED = "invoice_validation_failed"
    PO_FETCHED = "po_fetched"
    PO_NOT_FOUND = "po_not_found"
    PO_VALIDATION_FAILED = "po_validation_failed"
    RECONCILIATION_COMPLETED = "reconciliation_completed"
    INVESTIGATION_REQUESTED = "investigation_requested"
    INVESTIGATION_COMPLETED = "investigation_completed"
    INVESTIGATION_FAILED = "investigation_failed"
    INVESTIGATION_PREVIEW = "investigation_preview"
    REVIEW_REQUESTED = "review_requested"
    DECISION_SUBMITTED = "decision_submitted"
    DECISION_REFUSED = "decision_refused"
    DECISION_APPLIED = "decision_applied"
    INFORMATION_REQUESTED = "information_requested"
    INFORMATION_PROVIDED = "information_provided"
    INVOICE_CORRECTED = "invoice_corrected"
    APPROVAL_VOIDED = "approval_voided"
    ACTION_REQUESTED = "action_requested"
    ACTION_SUCCEEDED = "action_succeeded"
    ACTION_FAILED = "action_failed"
    ACTION_OUTCOME_UNKNOWN = "action_outcome_unknown"
    ACTION_RECONCILED = "action_reconciled"
    DUPLICATE_EXECUTION_PREVENTED = "duplicate_execution_prevented"
    REVIEW_OVERDUE_ESCALATED = "review_overdue_escalated"
    WORKFLOW_STALLED = "workflow_stalled"
    WORKFLOW_RECOVERED = "workflow_recovered"
    CASE_OUTCOME = "case_outcome"
    WORKFLOW_COMPLETED = "workflow_completed"
    WORKFLOW_FAILED = "workflow_failed"


class AuditEvent(StrictModel):
    event_id: str
    workflow_id: str
    event_type: AuditEventType
    timestamp: datetime
    actor: str  # "system:digital-worker" | "system:llm" | "human:<id>" | "operator:<id>"
    payload: dict[str, Any]  # JSON-safe output of safe_payload()
    correlation_id: str
    dedupe_key: str | None


class AuditLog(Protocol):
    """Append-only audit log. There is deliberately no update or delete method."""

    def record(
        self,
        *,
        workflow_id: str,
        event_type: AuditEventType,
        actor: str,
        payload: Mapping[str, Any],
        correlation_id: str,
        dedupe_key: str | None = None,
    ) -> str:
        """Append an event and return its id; an already-seen dedupe key returns the old id."""
        ...

    def list_events(self, workflow_id: str) -> list[AuditEvent]: ...


# ---- Payload safety ---------------------------------------------------------------------


def _looks_secret(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in SECRET_KEY_MARKERS)


def safe_payload(data: Any) -> Any:
    """JSON-safe copy: Decimal → str, datetimes → ISO, enums → value; secrets dropped."""
    if isinstance(data, BaseModel):
        return safe_payload(data.model_dump(mode="json"))
    if isinstance(data, Mapping):
        return {str(k): safe_payload(v) for k, v in data.items() if not _looks_secret(str(k))}
    if isinstance(data, list | tuple | set | frozenset):
        items = sorted(data, key=str) if isinstance(data, set | frozenset) else data
        return [safe_payload(v) for v in items]
    if isinstance(data, Enum):
        return safe_payload(data.value)
    if isinstance(data, Decimal):
        return str(data)
    if isinstance(data, datetime | date):
        return data.isoformat()
    if isinstance(data, str):
        return data if len(data) <= MAX_STRING else data[: MAX_STRING - 1] + "…"
    if data is None or isinstance(data, bool | int | float):
        return data
    return safe_payload(str(data))


# ---- In-memory implementation ----------------------------------------------------------


class InMemoryAuditLog:
    """Audit log for tests and the M2 graph; same contract as ``SqliteAuditLog``."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self._clock = clock
        self._events: list[AuditEvent] = []
        self._by_dedupe: dict[str, str] = {}

    def record(
        self,
        *,
        workflow_id: str,
        event_type: AuditEventType,
        actor: str,
        payload: Mapping[str, Any],
        correlation_id: str,
        dedupe_key: str | None = None,
    ) -> str:
        if dedupe_key is not None and dedupe_key in self._by_dedupe:
            return self._by_dedupe[dedupe_key]
        event = AuditEvent(
            event_id=str(uuid.uuid4()),
            workflow_id=workflow_id,
            event_type=event_type,
            timestamp=self._clock(),
            actor=actor,
            payload=safe_payload(dict(payload)),
            correlation_id=correlation_id,
            dedupe_key=dedupe_key,
        )
        self._events.append(event)
        if dedupe_key is not None:
            self._by_dedupe[dedupe_key] = event.event_id
        return event.event_id

    def list_events(self, workflow_id: str) -> list[AuditEvent]:
        return [e for e in self._events if e.workflow_id == workflow_id]


# ---- SQLite implementation --------------------------------------------------------------


_log = logging.getLogger("procurement_worker.audit")
_INFO_EVENTS = frozenset(
    {
        "workflow_started",
        "workflow_completed",
        "workflow_failed",
        "workflow_stalled",
        "workflow_recovered",
        "decision_submitted",
        "decision_refused",
        "action_succeeded",
        "action_failed",
        "action_outcome_unknown",
        "action_reconciled",
        "review_overdue_escalated",
    }
)


def _log_event(
    workflow_id: str, correlation_id: str, event_type: AuditEventType, payload: Mapping[str, Any]
) -> None:
    """One structured log line per new audit event: IDs, node and duration only (§33.4)."""
    name = event_type.value
    if name == "node_failed":
        level = logging.WARNING
    elif name in _INFO_EVENTS:
        level = logging.INFO
    else:
        level = logging.DEBUG
    if not _log.isEnabledFor(level):
        return
    node = payload.get("node")
    duration = payload.get("duration_ms")
    _log.log(
        level,
        "audit event %s",
        name,
        extra={
            "workflow_id": workflow_id,
            "correlation_id": correlation_id,
            "event_type": name,
            "node": node if isinstance(node, str) else None,
            "duration_ms": duration if isinstance(duration, int) else None,
        },
    )


class SqliteAuditLog:
    """Append-only audit log in ``audit_events`` (triggers refuse UPDATE and DELETE)."""

    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], datetime]) -> None:
        self.conn = conn
        self._clock = clock

    @transient_safe
    def record(
        self,
        *,
        workflow_id: str,
        event_type: AuditEventType,
        actor: str,
        payload: Mapping[str, Any],
        correlation_id: str,
        dedupe_key: str | None = None,
    ) -> str:
        event_id = str(uuid.uuid4())
        body = json.dumps(safe_payload(dict(payload)), sort_keys=True, ensure_ascii=False)
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO audit_events (event_id, dedupe_key, workflow_id, "
                "event_type, actor, correlation_id, timestamp, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event_id,
                    dedupe_key,
                    workflow_id,
                    event_type.value,
                    actor,
                    correlation_id,
                    iso(self._clock()),
                    body,
                ),
            )
            if cur.rowcount == 1:
                _log_event(workflow_id, correlation_id, event_type, payload)
                return event_id
            row = self.conn.execute(
                "SELECT event_id FROM audit_events WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
        if row is None:  # pragma: no cover - only a dedupe conflict can ignore the insert
            raise RuntimeError("audit insert ignored without a dedupe conflict")
        return str(row["event_id"])

    @transient_safe
    def list_events(self, workflow_id: str) -> list[AuditEvent]:
        rows = self.conn.execute(
            "SELECT * FROM audit_events WHERE workflow_id = ? ORDER BY seq", (workflow_id,)
        ).fetchall()
        return [
            AuditEvent(
                event_id=r["event_id"],
                workflow_id=r["workflow_id"],
                event_type=AuditEventType(r["event_type"]),
                timestamp=from_iso(r["timestamp"]),
                actor=r["actor"],
                payload=json.loads(r["payload"]),
                correlation_id=r["correlation_id"],
                dedupe_key=r["dedupe_key"],
            )
            for r in rows
        ]


# ---- @audited_node ------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeCall:
    """Identity of one node execution, used to build dedupe keys inside nodes."""

    workflow_id: str
    correlation_id: str
    task_id: str
    node: str
    attempt: int

    def key(self, suffix: str) -> str:
        return f"{self.workflow_id}:{self.task_id}:{self.node}:{suffix}"


def node_call(state: WorkflowState, runtime: Runtime[WorkerContext], node: str) -> NodeCall:
    info = runtime.execution_info
    workflow_id = state.get("workflow_id") or "unknown-workflow"
    return NodeCall(
        workflow_id=workflow_id,
        correlation_id=state.get("correlation_id") or workflow_id,
        task_id=info.task_id if info is not None else "no-task",
        node=node,
        attempt=info.node_attempt if info is not None else 1,
    )


NodeFn = TypeVar("NodeFn", bound=Callable[..., dict[str, Any]])


def audited_node(name: str) -> Callable[[NodeFn], NodeFn]:
    """Record ``node_started`` / ``node_completed`` / ``node_failed`` around a node.

    - interrupts (``GraphBubbleUp``) are re-raised untouched and record nothing more;
    - failures are recorded on every attempt (no dedupe key), then re-raised;
    - the written event ids are appended to the update's ``audit_event_ids``.
    """

    def decorate(fn: NodeFn) -> NodeFn:
        @functools.wraps(fn)
        def wrapper(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
            audit: AuditLog = runtime.context.audit
            call = node_call(state, runtime, name)
            started = audit.record(
                workflow_id=call.workflow_id,
                event_type=AuditEventType.NODE_STARTED,
                actor=SYSTEM_ACTOR,
                payload={"node": name, "attempt": call.attempt},
                correlation_id=call.correlation_id,
                dedupe_key=call.key("started"),
            )
            t0 = time.perf_counter()
            try:
                update = fn(state, runtime)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                audit.record(
                    workflow_id=call.workflow_id,
                    event_type=AuditEventType.NODE_FAILED,
                    actor=SYSTEM_ACTOR,
                    payload={
                        "node": name,
                        "attempt": call.attempt,
                        "error_class": type(exc).__name__,
                        "message": str(exc)[:MAX_ERROR_MESSAGE],
                    },
                    correlation_id=call.correlation_id,
                    dedupe_key=None,
                )
                raise
            duration_ms = int((time.perf_counter() - t0) * 1000)
            completed = audit.record(
                workflow_id=call.workflow_id,
                event_type=AuditEventType.NODE_COMPLETED,
                actor=SYSTEM_ACTOR,
                payload={
                    "node": name,
                    "attempt": call.attempt,
                    "duration_ms": duration_ms,
                    "route_reason": update.get("route_reason"),
                },
                correlation_id=call.correlation_id,
                dedupe_key=call.key("completed"),
            )
            out = dict(update)
            out["audit_event_ids"] = [*update.get("audit_event_ids", []), started, completed]
            return out

        return wrapper  # type: ignore[return-value]

    return decorate
