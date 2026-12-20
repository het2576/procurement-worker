"""WorkflowService facade used by the CLI and the API.

All graph calls go through ``_invoke`` (thread id = workflow id, injected context,
``durability="sync"``), serialised by a lock (single-process MVP, D-17). The service is
the only writer of human decisions: it validates a submission *before* resuming the
graph, so an invalid decision never touches the graph.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command

from procurement_worker import db
from procurement_worker.approval import REVIEW_REQUIRED, validate_decision, validate_information
from procurement_worker.audit import (
    LLM_ACTOR,
    SYSTEM_ACTOR,
    AuditEvent,
    AuditEventType,
    AuditLog,
    SqliteAuditLog,
)
from procurement_worker.config import (
    ReviewerRegistry,
    RulesConfig,
    Settings,
    load_reviewers,
    load_rules,
)
from procurement_worker.errors import (
    DecisionRejectedError,
    IntakeConflictError,
    WorkerError,
    WorkflowNotFoundError,
    WorkflowStalledError,
    WorkflowStateError,
)
from procurement_worker.execution import ActionExecutor, ActionStore, SimulatedAPSystem
from procurement_worker.graph import build_graph, make_checkpointer
from procurement_worker.ingestion import canonical_json, payload_sha256
from procurement_worker.investigation import Investigator
from procurement_worker.llm import make_llm_client
from procurement_worker.models import (
    ActionStatus,
    ApprovalDecision,
    ExecutionResult,
    InvestigationOutcome,
    ReconciliationResult,
    WorkflowStatus,
)
from procurement_worker.observability import log_context
from procurement_worker.repository import (
    DecisionRepository,
    IntakeRepository,
    JsonFilePORepository,
    PurchaseOrderRepository,
    WorkflowRecord,
    WorkflowRepository,
)
from procurement_worker.state import WorkerContext, WorkflowState

# Fixed namespace: the same intake id always maps to the same workflow (LangGraph thread).
WORKFLOW_NAMESPACE = uuid.UUID("a476c5a5-e8e7-452e-8d1d-cf8f676ce870")


AWAITING_INFORMATION = "AWAITING_INFORMATION"
ACTION_OUTCOME_UNKNOWN = "ACTION_OUTCOME_UNKNOWN"
_PAUSE_STATUS = {
    REVIEW_REQUIRED: WorkflowStatus.AWAITING_REVIEW,
    AWAITING_INFORMATION: WorkflowStatus.AWAITING_INFORMATION,
    ACTION_OUTCOME_UNKNOWN: WorkflowStatus.ACTION_UNKNOWN,
}


_RESUME_COMMAND = {
    REVIEW_REQUIRED: "decide",
    AWAITING_INFORMATION: "provide-info",
    ACTION_OUTCOME_UNKNOWN: "reconcile-actions",
}


def workflow_id_for(intake_id: str) -> str:
    return "wf-" + str(uuid.uuid5(WORKFLOW_NAMESPACE, intake_id))


def system_clock() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class StartResult:
    workflow_id: str
    created: bool
    status: WorkflowStatus


@dataclass(frozen=True)
class ActionResolution:
    workflow_id: str
    action_id: str
    finding: str  # EXECUTED | NOT_EXECUTED (per the simulated AP ledger)
    workflow_status: WorkflowStatus


@dataclass(frozen=True)
class WorkflowView:
    """Everything a reviewer, operator or API client needs to see about one workflow."""

    workflow_id: str
    intake_id: str
    status: WorkflowStatus
    reconciliation_status: str | None
    escalated: bool
    awaiting_since: str | None
    last_error: str | None
    created_at: str
    updated_at: str
    reconciliation_result: ReconciliationResult | None = None
    investigation: InvestigationOutcome | None = None
    decision: ApprovalDecision | None = None
    execution_result: ExecutionResult | None = None
    pending: dict[str, Any] | None = None  # the interrupt payload, if paused
    next_nodes: tuple[str, ...] = ()
    review_cycles: int = 0
    invoice_version: int = 1
    route_reason: str | None = None
    validation_errors: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        def dump(model: Any) -> Any:
            return model.model_dump(mode="json") if model is not None else None

        return {
            "workflow_id": self.workflow_id,
            "intake_id": self.intake_id,
            "status": self.status.value,
            "reconciliation_status": self.reconciliation_status,
            "escalated": self.escalated,
            "awaiting_since": self.awaiting_since,
            "last_error": self.last_error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "review_cycles": self.review_cycles,
            "invoice_version": self.invoice_version,
            "route_reason": self.route_reason,
            "reconciliation_result": dump(self.reconciliation_result),
            "investigation": dump(self.investigation),
            "decision": dump(self.decision),
            "execution_result": dump(self.execution_result),
            "validation_errors": self.validation_errors,
            "pending": self.pending,
            "next_nodes": list(self.next_nodes),
        }


class WorkflowService:
    def __init__(
        self,
        settings: Settings,
        rules: RulesConfig,
        reviewers: ReviewerRegistry,
        *,
        conn: sqlite3.Connection,
        checkpointer: BaseCheckpointSaver[Any],
        po_repo: PurchaseOrderRepository,
        clock: Callable[[], datetime] = system_clock,
        audit: AuditLog | None = None,
        investigator: Any = None,
        executor: ActionExecutor | None = None,
    ) -> None:
        self.settings = settings
        self.rules = rules
        self.reviewers = reviewers
        self.conn = conn
        self.clock = clock
        self.checkpointer = checkpointer
        self.audit: AuditLog = audit or SqliteAuditLog(conn, clock)
        self.intakes = IntakeRepository(conn)
        self.workflows = WorkflowRepository(conn, clock)
        self.decisions = DecisionRepository(conn)
        self.po_repo = po_repo
        if executor is None:
            self.actions = ActionStore(conn, clock)
            self.ap = SimulatedAPSystem(conn, clock)
            executor = ActionExecutor(self.actions, self.ap)
        else:
            self.actions = executor.store
            self.ap = executor.ap
        self.executor: ActionExecutor = executor
        if investigator is None and settings.investigation_enabled:
            investigator = Investigator(make_llm_client(settings), settings, rules, clock)
        self.investigator = investigator
        self.ctx = WorkerContext(
            settings=settings,
            rules=rules,
            reviewers=reviewers,
            po_repo=po_repo,
            audit=self.audit,
            clock=clock,
            workflows=self.workflows,
            decisions=self.decisions,
            investigator=investigator,
            executor=executor,
        )
        self.graph = build_graph(checkpointer=checkpointer)
        self._lock = threading.RLock()

    # ---- construction --------------------------------------------------------------

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        clock: Callable[[], datetime] = system_clock,
        po_repo: PurchaseOrderRepository | None = None,
        **kwargs: Any,
    ) -> WorkflowService:
        rules = load_rules(settings.rules_path)
        reviewers = load_reviewers(settings.reviewers_path, rules)
        conn = db.connect(settings.worker_db_path)
        db.migrate(conn)
        return cls(
            settings,
            rules,
            reviewers,
            conn=conn,
            checkpointer=make_checkpointer(settings.checkpoint_db_path),
            po_repo=po_repo or JsonFilePORepository(settings.po_directory),
            clock=clock,
            **kwargs,
        )

    def close(self) -> None:
        self.conn.close()
        saver_conn = getattr(self.checkpointer, "conn", None)
        if saver_conn is not None:
            saver_conn.close()

    # ---- graph access -----------------------------------------------------------------

    @staticmethod
    def config(workflow_id: str) -> RunnableConfig:
        return {"configurable": {"thread_id": workflow_id}}

    def _invoke(self, input_or_command: Any, workflow_id: str) -> dict[str, Any]:
        """The ONLY place the graph is invoked."""
        with (
            self._lock,
            log_context(workflow_id=workflow_id, correlation_id=self._correlation_id(workflow_id)),
        ):
            try:
                result: dict[str, Any] = self.graph.invoke(
                    input_or_command,
                    self.config(workflow_id),
                    context=self.ctx,
                    durability="sync",
                )
                return result
            except Exception as exc:
                self._mark_stalled(workflow_id, exc)
                raise WorkflowStalledError(
                    f"workflow {workflow_id} stalled: {type(exc).__name__}: {str(exc)[:200]}"
                ) from exc

    def _mark_stalled(self, workflow_id: str, exc: BaseException) -> None:
        message = f"{type(exc).__name__}: {str(exc)[:200]}"
        try:
            self.workflows.set_status(
                workflow_id,
                WorkflowStatus.STALLED,
                reason="graph failed after retries",
                audit=self.audit,
                correlation_id=self._correlation_id(workflow_id),
                dedupe_key=None,
            )
            self.workflows.update_case_fields(workflow_id, last_error=message)
            self.audit.record(
                workflow_id=workflow_id,
                event_type=AuditEventType.WORKFLOW_STALLED,
                actor=SYSTEM_ACTOR,
                payload={"error_class": type(exc).__name__, "message": str(exc)[:300]},
                correlation_id=self._correlation_id(workflow_id),
                dedupe_key=None,
            )
        except Exception:  # pragma: no cover - the DB itself may be the failure
            pass

    def _correlation_id(self, workflow_id: str) -> str:
        record = self.intakes.get_by_workflow(workflow_id)
        return record.correlation_id if record else workflow_id

    def _state(self, workflow_id: str) -> WorkflowState:
        snapshot = self.graph.get_state(self.config(workflow_id))
        values: WorkflowState = snapshot.values  # type: ignore[assignment]
        return values

    def _require(self, workflow_id: str) -> Any:
        record = self.workflows.get(workflow_id)
        if record is None:
            raise WorkflowNotFoundError(f"unknown workflow {workflow_id}")
        return record

    # ---- intake -------------------------------------------------------------------------

    def start(
        self, intake_id: str, payload: dict[str, Any], *, correlation_id: str | None = None
    ) -> StartResult:
        """Start a workflow for an intake; repeated intakes never create a second workflow."""
        workflow_id = workflow_id_for(intake_id)
        sha = payload_sha256(payload)
        corr = correlation_id or str(uuid.uuid4())
        with self._lock, db.transaction(self.conn):
            record, created = self.intakes.insert_or_get(
                intake_id, workflow_id, sha, canonical_json(payload), corr, self.clock()
            )
            if created:
                self.workflows.create(workflow_id, intake_id)
        if not created:
            existing = record.workflow_id
            if record.payload_sha256 == sha:
                self.audit.record(
                    workflow_id=existing,
                    event_type=AuditEventType.DUPLICATE_INTAKE_IGNORED,
                    actor=SYSTEM_ACTOR,
                    payload={"intake_id": intake_id, "payload_sha256": sha},
                    correlation_id=corr,
                )
                return StartResult(existing, False, self._require(existing).status)
            self.audit.record(
                workflow_id=existing,
                event_type=AuditEventType.INTAKE_CONFLICT_REJECTED,
                actor=SYSTEM_ACTOR,
                payload={
                    "intake_id": intake_id,
                    "stored_sha256": record.payload_sha256,
                    "received_sha256": sha,
                },
                correlation_id=corr,
            )
            raise IntakeConflictError(
                f"intake {intake_id} was already received with a different payload"
            )
        self._invoke(
            {
                "workflow_id": workflow_id,
                "intake_id": intake_id,
                "correlation_id": corr,
                "raw_invoice": payload,
            },
            workflow_id,
        )
        return StartResult(workflow_id, True, self._require(workflow_id).status)

    # ---- inspection ---------------------------------------------------------------------

    def get(self, workflow_id: str) -> WorkflowView:
        record = self._require(workflow_id)
        snapshot = self.graph.get_state(self.config(workflow_id))
        values: dict[str, Any] = dict(snapshot.values or {})
        interrupts = getattr(snapshot, "interrupts", ()) or ()
        pending = interrupts[0].value if interrupts else None
        return WorkflowView(
            workflow_id=record.workflow_id,
            intake_id=record.intake_id,
            status=record.status,
            reconciliation_status=record.reconciliation_status,
            escalated=record.escalated,
            awaiting_since=record.awaiting_since,
            last_error=record.last_error,
            created_at=record.created_at,
            updated_at=record.updated_at,
            reconciliation_result=values.get("reconciliation_result"),
            investigation=values.get("investigation"),
            decision=values.get("decision"),
            execution_result=values.get("execution_result"),
            pending=pending,
            next_nodes=tuple(snapshot.next or ()),
            review_cycles=values.get("review_cycles") or 0,
            invoice_version=values.get("invoice_version") or 1,
            route_reason=values.get("route_reason"),
            validation_errors=[
                i.model_dump(mode="json") for i in values.get("validation_errors") or []
            ],
        )

    def _pending(self, workflow_id: str) -> dict[str, Any] | None:
        snapshot = self.graph.get_state(self.config(workflow_id))
        interrupts = getattr(snapshot, "interrupts", ()) or ()
        value = interrupts[0].value if interrupts else None
        return value if isinstance(value, dict) else None

    def _sync_pause_status(self, workflow_id: str) -> None:
        """If the graph re-paused (an in-graph refusal), put the row back to the pause status."""
        pending = self._pending(workflow_id)
        target = _PAUSE_STATUS.get(str(pending.get("type"))) if pending else None
        record = self._require(workflow_id)
        if target is not None and record.status is WorkflowStatus.IN_PROGRESS:
            self.workflows.set_status(
                workflow_id,
                target,
                reason="graph refused the submission; paused again",
                audit=self.audit,
                correlation_id=self._correlation_id(workflow_id),
                dedupe_key=None,
            )

    def _refused(
        self, workflow_id: str, actor_id: Any, exc: DecisionRejectedError, kind: str
    ) -> None:
        actor = (
            f"human:{str(actor_id)[:64]}" if isinstance(actor_id, str) and actor_id else "unknown"
        )
        self.audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.DECISION_REFUSED,
            actor=actor,
            payload={"code": exc.code, "message": exc.message, "where": "service", "kind": kind},
            correlation_id=self._correlation_id(workflow_id),
        )

    # ---- human input --------------------------------------------------------------------

    def submit_decision(self, workflow_id: str, decision_input: Mapping[str, Any]) -> WorkflowView:
        """Validate, record and apply a reviewer decision (§30.5).

        An invalid decision raises ``DecisionRejectedError`` and never touches the graph.
        """
        record = self._require(workflow_id)
        pending = self._pending(workflow_id)
        if record.status is not WorkflowStatus.AWAITING_REVIEW or (
            pending is None or pending.get("type") != REVIEW_REQUIRED
        ):
            raise WorkflowStateError(
                f"NOT_AWAITING: workflow {workflow_id} is {record.status}; decisions are only "
                "accepted in AWAITING_REVIEW"
            )
        reviewer_id = decision_input.get("reviewer_id")
        try:
            decision = validate_decision(
                decision_input,
                packet=pending,
                registry=self.reviewers,
                rules=self.rules,
                workflow_id=workflow_id,
                now=self.clock(),
                current_invoice=self._state(workflow_id).get("raw_invoice"),
            )
        except DecisionRejectedError as exc:
            self._refused(workflow_id, reviewer_id, exc, "decision")
            raise
        actor = f"human:{decision.reviewer_id}"
        corr = self._correlation_id(workflow_id)
        with self._lock:
            with db.transaction(self.conn):
                won = self.workflows.compare_and_set_status(
                    workflow_id,
                    WorkflowStatus.AWAITING_REVIEW,
                    WorkflowStatus.IN_PROGRESS,
                    audit=self.audit,
                    reason=f"decision {decision.decision} submitted",
                    correlation_id=corr,
                    actor=actor,
                )
                if not won:
                    raise WorkflowStateError(
                        f"NOT_AWAITING: workflow {workflow_id} is no longer AWAITING_REVIEW "
                        "(another decision was submitted first)"
                    )
                self.decisions.append(decision)
                self.audit.record(
                    workflow_id=workflow_id,
                    event_type=AuditEventType.DECISION_SUBMITTED,
                    actor=actor,
                    payload={
                        "decision_id": decision.decision_id,
                        "decision": decision.decision,
                        "review_cycle": decision.review_cycle,
                        "corrections": [c.model_dump() for c in decision.corrections],
                    },
                    correlation_id=corr,
                    dedupe_key=f"{workflow_id}:decision_submitted:{decision.decision_id}",
                )
            self._invoke(Command(resume=decision.model_dump(mode="json")), workflow_id)
            self._sync_pause_status(workflow_id)
        return self.get(workflow_id)

    def provide_information(self, workflow_id: str, actor_id: str, note: str) -> WorkflowView:
        """Provide requested information; the case is re-evaluated from ``validate_invoice``."""
        record = self._require(workflow_id)
        pending = self._pending(workflow_id)
        if record.status is not WorkflowStatus.AWAITING_INFORMATION or (
            pending is None or pending.get("type") != AWAITING_INFORMATION
        ):
            raise WorkflowStateError(
                f"NOT_AWAITING: workflow {workflow_id} is {record.status}; information is only "
                "accepted in AWAITING_INFORMATION"
            )
        try:
            info = validate_information(
                {"actor_id": actor_id, "note": note}, registry=self.reviewers, now=self.clock()
            )
        except DecisionRejectedError as exc:
            self._refused(workflow_id, actor_id, exc, "information")
            raise
        with self._lock:
            won = self.workflows.compare_and_set_status(
                workflow_id,
                WorkflowStatus.AWAITING_INFORMATION,
                WorkflowStatus.IN_PROGRESS,
                audit=self.audit,
                reason="information provided",
                correlation_id=self._correlation_id(workflow_id),
                actor=f"human:{info.actor_id}",
            )
            if not won:
                raise WorkflowStateError(
                    f"NOT_AWAITING: workflow {workflow_id} is no longer AWAITING_INFORMATION"
                )
            self._invoke(Command(resume=info.model_dump(mode="json")), workflow_id)
            self._sync_pause_status(workflow_id)
        return self.get(workflow_id)

    # ---- operator actions ---------------------------------------------------------------

    def _require_operator(self, operator_id: str) -> str:
        if not self.reviewers.is_operator(operator_id):
            raise DecisionRejectedError(
                "NOT_OPERATOR", f"{operator_id!r} is not a registered operator"
            )
        return f"operator:{operator_id}"

    def resolve_unknown_actions(
        self, operator_id: str, *, workflow_id: str | None = None
    ) -> list[ActionResolution]:
        """§31.6: settle every UNKNOWN action against the AP system, then resume its workflow.

        The AP system's ledger decides: a row found → SUCCEEDED; none → FAILED ("confirmed not
        executed"). The resume value is only a nudge; the node re-reads the actions table.
        ``workflow_id`` limits the sweep to one workflow (the API's ``/resume``).
        """
        actor = self._require_operator(operator_id)
        resolutions: list[ActionResolution] = []
        for action in self.actions.list_by_status(ActionStatus.UNKNOWN):
            if workflow_id is not None and action.workflow_id != workflow_id:
                continue
            ledger = self.ap.lookup(action.idempotency_key)
            if ledger is not None:
                row = self.actions.mark_succeeded(action.action_id, str(ledger["external_ref"]))
                finding = "EXECUTED"
            else:
                row = self.actions.mark_failed(action.action_id, "confirmed not executed")
                finding = "NOT_EXECUTED"
            corr = self._correlation_id(action.workflow_id)
            self.audit.record(
                workflow_id=action.workflow_id,
                event_type=AuditEventType.ACTION_RECONCILED,
                actor=actor,
                payload={
                    "action_id": row.action_id,
                    "idempotency_key": row.idempotency_key,
                    "finding": finding,
                    "status": row.status,
                    "external_ref": row.external_ref,
                    "attempts": row.attempts,
                },
                correlation_id=corr,
            )
            status = self._resume_reconciled(action.workflow_id, actor, corr)
            resolutions.append(ActionResolution(action.workflow_id, row.action_id, finding, status))
        return resolutions

    def _resume_reconciled(self, workflow_id: str, actor: str, corr: str) -> WorkflowStatus:
        pending = self._pending(workflow_id)
        if pending is None or pending.get("type") != ACTION_OUTCOME_UNKNOWN:
            return self._require(workflow_id).status  # e.g. STALLED: recovery resumes it
        with self._lock:
            won = self.workflows.compare_and_set_status(
                workflow_id,
                WorkflowStatus.ACTION_UNKNOWN,
                WorkflowStatus.IN_PROGRESS,
                audit=self.audit,
                reason="action outcome reconciled by an operator",
                correlation_id=corr,
                actor=actor,
            )
            if won:
                self._invoke(Command(resume={"reconciled_by": actor}), workflow_id)
                self._sync_pause_status(workflow_id)
        return self._require(workflow_id).status

    def recover(self, workflow_id: str, operator_id: str) -> WorkflowView:
        """Resume a STALLED workflow (or an IN_PROGRESS one left mid-run) from its checkpoint.

        Completed nodes are not re-run: LangGraph resumes the pending tasks only. Workflows paused
        for a human or an operator are refused; they have their own commands.
        """
        actor = self._require_operator(operator_id)
        record = self._require(workflow_id)
        snapshot = self.graph.get_state(self.config(workflow_id))
        pending = self._pending(workflow_id)
        if pending is not None:
            command = _RESUME_COMMAND.get(str(pending.get("type")), "the matching command")
            raise WorkflowStateError(
                f"workflow {workflow_id} is paused ({pending.get('type')}); use {command}, "
                "not recover"
            )
        if record.status not in (WorkflowStatus.STALLED, WorkflowStatus.IN_PROGRESS):
            raise WorkflowStateError(
                f"workflow {workflow_id} is {record.status}; only STALLED or interrupted "
                "IN_PROGRESS workflows can be recovered"
            )
        if not snapshot.next:
            raise WorkflowStateError(f"workflow {workflow_id} has no pending step to resume")
        corr = self._correlation_id(workflow_id)
        with self._lock:
            if record.status is WorkflowStatus.STALLED:
                won = self.workflows.compare_and_set_status(
                    workflow_id,
                    WorkflowStatus.STALLED,
                    WorkflowStatus.IN_PROGRESS,
                    audit=self.audit,
                    reason="recovery requested",
                    correlation_id=corr,
                    actor=actor,
                )
                if not won:
                    raise WorkflowStateError(f"workflow {workflow_id} is no longer STALLED")
            self.audit.record(
                workflow_id=workflow_id,
                event_type=AuditEventType.WORKFLOW_RECOVERED,
                actor=actor,
                payload={
                    "from_status": record.status,
                    "next_nodes": list(snapshot.next),
                    "last_error": record.last_error,
                },
                correlation_id=corr,
            )
            self._invoke(None, workflow_id)
            self._sync_pause_status(workflow_id)
        return self.get(workflow_id)

    def recover_all(
        self, operator_id: str, older_than_minutes: float = 5
    ) -> list[tuple[str, WorkflowStatus | str]]:
        """Recover every STALLED or stuck IN_PROGRESS workflow not updated for N minutes."""
        self._require_operator(operator_id)
        cutoff = self.clock() - timedelta(minutes=older_than_minutes)
        outcomes: list[tuple[str, WorkflowStatus | str]] = []
        for record in self.workflows.find_by_status(
            (WorkflowStatus.STALLED, WorkflowStatus.IN_PROGRESS), older_than=cutoff
        ):
            try:
                outcomes.append(
                    (record.workflow_id, self.recover(record.workflow_id, operator_id).status)
                )
            except WorkerError as exc:
                outcomes.append((record.workflow_id, f"not recovered: {exc}"))
        return outcomes

    def sweep_overdue(
        self, now: datetime | None = None, *, operator_id: str | None = None
    ) -> list[str]:
        """Escalate reviews paused longer than ``review.sla_hours`` (PRD §10, D-18).

        It NEVER decides, resumes, approves, rejects or changes the workflow status: it only
        flags the case and records ``review_overdue_escalated``. Returns newly escalated ids.
        """
        actor = self._require_operator(operator_id) if operator_id else SYSTEM_ACTOR
        now = now or self.clock()
        cutoff = now - timedelta(hours=self.rules.review.sla_hours)
        escalated: list[str] = []
        for record in self.workflows.find_by_status(
            (WorkflowStatus.AWAITING_REVIEW, WorkflowStatus.AWAITING_INFORMATION)
        ):
            since = record.awaiting_since
            if since is None or db.from_iso(since) >= cutoff:
                continue
            if not self.workflows.escalate(record.workflow_id, since):
                continue
            self.audit.record(
                workflow_id=record.workflow_id,
                event_type=AuditEventType.REVIEW_OVERDUE_ESCALATED,
                actor=actor,
                payload={
                    "status": record.status,
                    "awaiting_since": since,
                    "sla_hours": self.rules.review.sla_hours,
                },
                correlation_id=self._correlation_id(record.workflow_id),
                dedupe_key=f"{record.workflow_id}:review_overdue_escalated:{since}",
            )
            escalated.append(record.workflow_id)
        return escalated

    def list_workflows(
        self, status: WorkflowStatus | None = None, *, escalated: bool | None = None
    ) -> list[WorkflowRecord]:
        return self.workflows.list_workflows(status, escalated)

    def preview_investigation(self, workflow_id: str) -> InvestigationOutcome:
        """Re-run ONLY the Investigator for a paused case (T4.4). Never invokes the graph.

        The result is recorded as ``investigation_preview`` and is not written to state.
        """
        record = self._require(workflow_id)
        if record.status not in (
            WorkflowStatus.AWAITING_REVIEW,
            WorkflowStatus.AWAITING_INFORMATION,
        ):
            raise WorkflowStateError(
                f"workflow {workflow_id} is {record.status}; previews need a paused case"
            )
        state = self._state(workflow_id)
        result = state.get("reconciliation_result")
        if result is None or state.get("invoice") is None:
            raise WorkflowStateError(f"workflow {workflow_id} has no reconciled invoice to explain")
        investigator = self.investigator or Investigator(
            make_llm_client(self.settings), self.settings, self.rules, self.clock
        )
        if not self.settings.investigation_enabled:
            # An explicit preview runs even when the in-graph step is disabled.
            investigator = Investigator(
                investigator.client,
                self.settings.model_copy(update={"investigation_enabled": True}),
                self.rules,
                self.clock,
            )
        outcome = investigator.investigate(
            result, state.get("invoice"), state.get("purchase_order")
        )
        self.audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.INVESTIGATION_PREVIEW,
            actor=LLM_ACTOR,
            payload={
                "status": outcome.status,
                "provider": outcome.provider,
                "model": outcome.model,
                "prompt_version": outcome.prompt_version,
                "input_sha256": outcome.input_sha256,
                "attempts": outcome.attempts,
                "latency_ms": outcome.latency_ms,
                "error": outcome.error,
            },
            correlation_id=self._correlation_id(workflow_id),
        )
        return outcome

    def events(self, workflow_id: str) -> list[AuditEvent]:
        self._require(workflow_id)
        return self.audit.list_events(workflow_id)
