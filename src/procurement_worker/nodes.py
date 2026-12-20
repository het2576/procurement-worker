"""LangGraph node functions (PRD §26.2).

Every node: ``(state, runtime) -> dict`` partial update, wrapped by ``@audited_node``,
sets ``route_reason``. Dependencies come only from ``runtime.context``. Every side
effect is idempotent (audit dedupe keys from the task id; status updates are
compare-free overwrites with dedupe-keyed transition events). Data problems are
returned as state, never raised, so retry policies never retry them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langgraph.errors import GraphBubbleUp
from langgraph.types import interrupt
from pydantic import ValidationError

from procurement_worker import approval, execution, reconciliation, validation
from procurement_worker.audit import (
    LLM_ACTOR,
    SYSTEM_ACTOR,
    AuditEventType,
    NodeCall,
    audited_node,
    node_call,
)
from procurement_worker.errors import ConfigError, DecisionRejectedError
from procurement_worker.models import (
    ActionStatus,
    ApprovalChoice,
    ApprovalDecision,
    ApprovalStatus,
    ExecutionResult,
    InformationProvided,
    InvestigationOutcome,
    InvestigationStatus,
    ReconciliationStatus,
    WorkflowError,
    WorkflowStatus,
)

if TYPE_CHECKING:
    from langgraph.runtime import Runtime

    from procurement_worker.state import WorkerContext, WorkflowState

# Fields produced later in the graph, in order (§26.2 "clears downstream fields").
DOWNSTREAM_FIELDS: tuple[str, ...] = (
    "po_lookup",
    "purchase_order",
    "comparison",
    "reconciliation_result",
    "investigation",
    "proposed_action",
    "review_packet",
    "decision",
    "execution_result",
)


def reset_downstream(from_node: str) -> dict[str, Any]:
    """Fields to set to ``None`` so a re-evaluation never sees an earlier cycle's results."""
    if from_node == "validate_invoice":
        fields = DOWNSTREAM_FIELDS
    elif from_node == "fetch_purchase_order":
        fields = DOWNSTREAM_FIELDS[DOWNSTREAM_FIELDS.index("purchase_order") :]
    else:
        raise ValueError(f"reset_downstream is not defined for {from_node!r}")
    return dict.fromkeys(fields)


# ---- Helpers -------------------------------------------------------------------------------


class _Emitter:
    """Records domain events for one node call with task-id dedupe keys."""

    def __init__(self, ctx: WorkerContext, call: NodeCall) -> None:
        self.ctx = ctx
        self.call = call
        self.ids: list[str] = []

    def event(
        self,
        event_type: AuditEventType,
        payload: dict[str, Any],
        *,
        suffix: str | None = None,
        actor: str = SYSTEM_ACTOR,
        dedupe_key: str | None = None,
    ) -> str:
        key = dedupe_key or self.call.key(suffix or event_type.value)
        event_id = self.ctx.audit.record(
            workflow_id=self.call.workflow_id,
            event_type=event_type,
            actor=actor,
            payload=payload,
            correlation_id=self.call.correlation_id,
            dedupe_key=key,
        )
        self.ids.append(event_id)
        return event_id

    def set_status(self, new_status: WorkflowStatus, reason: str) -> None:
        """Keep the workflows table in step (no-op without a workflow repository)."""
        repo = self.ctx.workflows
        if repo is None:
            return
        repo.set_status(
            self.call.workflow_id,
            new_status,
            reason=reason,
            audit=self.ctx.audit,
            correlation_id=self.call.correlation_id,
            dedupe_key=self.call.key(f"status:{new_status}"),
        )

    def case_fields(self, **fields: Any) -> None:
        repo = self.ctx.workflows
        if repo is not None:
            repo.update_case_fields(self.call.workflow_id, **fields)

    def update(self, base: dict[str, Any] | None = None, /, **values: Any) -> dict[str, Any]:
        """Partial state update: ``base`` (e.g. cleared fields) overridden by ``values``."""
        return {**(base or {}), **values, "audit_event_ids": list(self.ids)}


def _begin(
    state: WorkflowState, runtime: Runtime[WorkerContext], node: str
) -> tuple[WorkerContext, _Emitter]:
    ctx = runtime.context
    return ctx, _Emitter(ctx, node_call(state, runtime, node))


def _require(state: WorkflowState, key: str, node: str) -> Any:
    value = state.get(key)
    if value is None:
        raise ValueError(f"{node}: state has no {key}")
    return value


# ---- 1. intake_invoice -------------------------------------------------------------------


@audited_node("intake_invoice")
def intake_invoice(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    ctx, em = _begin(state, runtime, "intake_invoice")
    em.event(
        AuditEventType.WORKFLOW_STARTED,
        {"intake_id": state.get("intake_id"), "rules_version": ctx.rules.rules_version},
        dedupe_key=f"{em.call.workflow_id}:workflow_started",
    )
    em.set_status(WorkflowStatus.IN_PROGRESS, "intake accepted")
    return em.update(
        workflow_status=WorkflowStatus.IN_PROGRESS,
        invoice_version=state.get("invoice_version") or 1,
        review_cycles=0,
        approval_status=ApprovalStatus.NOT_REQUIRED,
        information=[],
        route_reason="Intake accepted; validating the invoice next.",
    )


# ---- 2. validate_invoice --------------------------------------------------------------


@audited_node("validate_invoice")
def validate_invoice(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    ctx, em = _begin(state, runtime, "validate_invoice")
    raw = _require(state, "raw_invoice", "validate_invoice")
    version = state.get("invoice_version") or 1
    parsed = validation.parse_invoice(raw, ctx.rules, today=ctx.clock().date())
    cleared = reset_downstream("validate_invoice")
    issues_payload = [{"pointer": i.pointer, "error_type": i.error_type} for i in parsed.issues]

    if parsed.invoice is not None:
        inv = parsed.invoice
        em.event(
            AuditEventType.INVOICE_VALIDATED,
            {"invoice_id": inv.invoice_id, "invoice_version": version, "po_id": inv.po_id},
        )
        em.case_fields(supplier_id=inv.supplier_id, invoice_id=inv.invoice_id, po_id=inv.po_id)
        return em.update(
            cleared,
            invoice=inv,
            validation_errors=[],
            error=None,
            route_reason=f"Invoice {inv.invoice_id} v{version} is valid; fetching PO {inv.po_id}.",
        )

    em.event(
        AuditEventType.INVOICE_VALIDATION_FAILED,
        {"status": parsed.status, "invoice_version": version, "issues": issues_payload},
    )
    if parsed.status is ReconciliationStatus.INCOMPLETE_DATA:
        result = reconciliation.result_for_incomplete_invoice(
            raw, parsed.issues, ctx.rules, invoice_version=version
        )
        em.case_fields(
            reconciliation_status=result.status,
            invoice_id=result.invoice_id,
            po_id=result.po_id,
        )
        missing = ", ".join(i.pointer for i in parsed.issues)
        return em.update(
            cleared,
            invoice=None,
            validation_errors=parsed.issues,
            reconciliation_result=result,
            error=None,
            route_reason=f"Required data is missing ({missing}); a human must resolve it.",
        )

    em.case_fields(reconciliation_status=ReconciliationStatus.INVALID_INPUT)
    pointers = ", ".join(i.pointer for i in parsed.issues)
    return em.update(
        cleared,
        invoice=None,
        validation_errors=parsed.issues,
        error=WorkflowError(
            code="INVALID_INPUT",
            message=f"Invoice failed validation at {pointers}."[:300],
            node="validate_invoice",
            retryable=False,
        ),
        route_reason=f"Invoice is invalid ({pointers}); it cannot be processed.",
    )


# ---- 3. fetch_purchase_order -----------------------------------------------------------


@audited_node("fetch_purchase_order")
def fetch_purchase_order(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    ctx, em = _begin(state, runtime, "fetch_purchase_order")
    invoice = _require(state, "invoice", "fetch_purchase_order")
    lookup = ctx.po_repo.get(invoice.po_id)  # transient errors propagate to the RetryPolicy
    cleared = reset_downstream("fetch_purchase_order")
    if lookup.found:
        em.event(
            AuditEventType.PO_FETCHED,
            {"po_id": lookup.po_id, "version": lookup.version, "source": lookup.source},
        )
        return em.update(
            cleared,
            po_lookup=lookup,
            route_reason=f"PO {lookup.po_id} v{lookup.version} found; validating it.",
        )
    result = reconciliation.result_for_po_not_found(
        invoice, ctx.rules, invoice_version=state.get("invoice_version") or 1
    )
    em.event(AuditEventType.PO_NOT_FOUND, {"po_id": lookup.po_id})
    em.case_fields(reconciliation_status=result.status)
    return em.update(
        cleared,
        po_lookup=lookup,
        reconciliation_result=result,
        route_reason=f"No PO found for {lookup.po_id}; none will be fabricated. Human review.",
    )


# ---- 4. validate_purchase_order --------------------------------------------------------


@audited_node("validate_purchase_order")
def validate_purchase_order(
    state: WorkflowState, runtime: Runtime[WorkerContext]
) -> dict[str, Any]:
    ctx, em = _begin(state, runtime, "validate_purchase_order")
    lookup = _require(state, "po_lookup", "validate_purchase_order")
    invoice = _require(state, "invoice", "validate_purchase_order")
    parsed = validation.parse_purchase_order(lookup.raw or {}, ctx.rules)
    if parsed.purchase_order is not None:
        po = parsed.purchase_order
        return em.update(
            purchase_order=po,
            route_reason=f"PO {po.po_id} v{po.version} is valid; reconciling.",
        )
    result = reconciliation.result_for_invalid_po(
        invoice, parsed.issues, ctx.rules, po_version=lookup.version
    )
    em.event(
        AuditEventType.PO_VALIDATION_FAILED,
        {
            "po_id": lookup.po_id,
            "version": lookup.version,
            "issues": [{"pointer": i.pointer, "error_type": i.error_type} for i in parsed.issues],
        },
    )
    em.case_fields(reconciliation_status=result.status)
    return em.update(
        purchase_order=None,
        reconciliation_result=result,
        route_reason=f"PO record {lookup.po_id} is invalid; the case is blocked for review.",
    )


# ---- 5. reconcile_records ------------------------------------------------------------------


def _duplicate_workflow_ids(state: WorkflowState, ctx: WorkerContext) -> list[str]:
    """R-12 hook: other non-INVALID workflows with the same supplier + invoice number."""
    repo = ctx.workflows
    invoice = state.get("invoice")
    if repo is None or invoice is None:
        return []
    found: list[str] = repo.find_other_workflows_for_invoice(
        invoice.supplier_id, invoice.invoice_id, exclude_workflow_id=state.get("workflow_id")
    )
    return found


@audited_node("reconcile_records")
def reconcile_records(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    ctx, em = _begin(state, runtime, "reconcile_records")
    invoice = _require(state, "invoice", "reconcile_records")
    po = _require(state, "purchase_order", "reconcile_records")
    outcome = reconciliation.compare(
        invoice,
        po,
        ctx.rules,
        invoice_version=state.get("invoice_version") or 1,
        duplicate_workflow_ids=_duplicate_workflow_ids(state, ctx),
    )
    return em.update(
        comparison=outcome,
        route_reason=(
            f"Compared {len(outcome.checks)} checks; found {len(outcome.discrepancies)} "
            "discrepancies."
        ),
    )


# ---- 6. classify_result --------------------------------------------------------------------


@audited_node("classify_result")
def classify_result(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    ctx, em = _begin(state, runtime, "classify_result")
    outcome = _require(state, "comparison", "classify_result")
    invoice = _require(state, "invoice", "classify_result")
    po = _require(state, "purchase_order", "classify_result")
    result = reconciliation.result_from_outcome(outcome, invoice, po, ctx.rules)
    em.event(
        AuditEventType.RECONCILIATION_COMPLETED,
        {
            "status": result.status,
            "discrepancy_ids": [d.discrepancy_id for d in result.discrepancies],
            "po_id": result.po_id,
            "po_version": result.po_version,
            "invoice_version": state.get("invoice_version") or 1,
            "rules_version": result.rules_version,
            "checks": [
                {"check": f"{c.check_id}:{c.scope}", "outcome": c.outcome} for c in result.checks
            ],
        },
    )
    em.case_fields(reconciliation_status=result.status)
    reasons = {
        ReconciliationStatus.MATCHED: "All checks passed; marking reconciled (not paid).",
        ReconciliationStatus.DISCREPANCY: "Discrepancies found; investigating before review.",
        ReconciliationStatus.BLOCKED: "A precondition failed; blocked, investigating for review.",
        ReconciliationStatus.INCOMPLETE_DATA: "Data is incomplete; routing to human review.",
    }
    return em.update(
        reconciliation_result=result,
        route_reason=reasons.get(result.status, f"Classified as {result.status}."),
    )


# ---- 7. investigate_discrepancy ------------------------------------------------------------


def _disabled_outcome(ctx: WorkerContext, status: InvestigationStatus) -> InvestigationOutcome:
    return InvestigationOutcome(
        status=status,
        summary=None,
        provider="none",
        model=None,
        prompt_version=ctx.rules.investigation.prompt_version,
        attempts=0,
        latency_ms=None,
        input_sha256=None,
        error=None,
    )


INVESTIGATION_WRITABLE = frozenset({"investigation", "route_reason", "audit_event_ids"})


@audited_node("investigate_discrepancy")
def investigate_discrepancy(
    state: WorkflowState, runtime: Runtime[WorkerContext]
) -> dict[str, Any]:
    ctx, em = _begin(state, runtime, "investigate_discrepancy")
    result = _require(state, "reconciliation_result", "investigate_discrepancy")
    if result.status not in ctx.rules.investigation.statuses:
        outcome = _disabled_outcome(ctx, InvestigationStatus.SKIPPED)
        reason = f"Investigation skipped for status {result.status}; routing to review."
    elif not ctx.settings.investigation_enabled or ctx.investigator is None:
        outcome = _disabled_outcome(ctx, InvestigationStatus.DISABLED)
        reason = "Investigation is disabled; routing deterministic findings to review."
    else:
        outcome = _run_investigator(state, ctx, em)
        reason = f"Investigation {outcome.status}; routing to review (AI output is advisory)."
    update = em.update(investigation=outcome, route_reason=reason)
    # Structural guarantee (§32.8 layer 5): the LLM step may write nothing else.
    extra = set(update) - INVESTIGATION_WRITABLE
    if extra:
        raise AssertionError(f"investigate_discrepancy tried to write {sorted(extra)}")
    return update


def _run_investigator(
    state: WorkflowState, ctx: WorkerContext, em: _Emitter
) -> InvestigationOutcome:
    """Advisory LLM step. Never raises (GraphBubbleUp aside): failures become statuses."""
    result = state["reconciliation_result"]
    assert result is not None
    investigator = ctx.investigator
    invoice, po = state.get("invoice"), state.get("purchase_order")
    try:
        describe = getattr(investigator, "describe_request", None)
        request: dict[str, Any] = dict(describe(result, invoice, po)) if describe else {}
        request["timeout_s"] = ctx.settings.llm_timeout_seconds
        em.event(AuditEventType.INVESTIGATION_REQUESTED, request, actor=LLM_ACTOR)
        outcome: InvestigationOutcome = investigator.investigate(result, invoice, po)
    except GraphBubbleUp:
        raise
    except Exception as exc:  # the investigator should never raise; degrade if it does
        outcome = InvestigationOutcome(
            status=InvestigationStatus.UNAVAILABLE,
            summary=None,
            provider=str(getattr(getattr(investigator, "client", None), "provider", "unknown")),
            model=None,
            prompt_version=ctx.rules.investigation.prompt_version,
            attempts=0,
            latency_ms=None,
            input_sha256=None,
            error=f"{type(exc).__name__}: {str(exc)[:200]}",
        )
    payload = {
        "status": outcome.status,
        "provider": outcome.provider,
        "model": outcome.model,
        "prompt_version": outcome.prompt_version,
        "input_sha256": outcome.input_sha256,
        "attempts": outcome.attempts,
        "latency_ms": outcome.latency_ms,
        "error": outcome.error,
    }
    event = (
        AuditEventType.INVESTIGATION_COMPLETED
        if outcome.status is InvestigationStatus.COMPLETED
        else AuditEventType.INVESTIGATION_FAILED
    )
    em.event(event, payload, actor=LLM_ACTOR)
    return outcome


# ---- 8. route_for_review -------------------------------------------------------------------


@audited_node("route_for_review")
def route_for_review(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    ctx, em = _begin(state, runtime, "route_for_review")
    result = _require(state, "reconciliation_result", "route_for_review")
    cycles = (state.get("review_cycles") or 0) + 1
    proposed = approval.proposed_action_for(result, ctx.rules)
    packet = approval.build_review_packet(
        {**state, "review_cycles": cycles, "proposed_action": proposed}, ctx.rules
    )
    em.event(
        AuditEventType.REVIEW_REQUESTED,
        {
            "review_cycle": cycles,
            "reconciliation_status": result.status,
            "discrepancy_ids": [d.discrepancy_id for d in result.discrepancies],
            "proposed_action": proposed.action_type,
            "allowed_decisions": packet["allowed_decisions"],
        },
    )
    em.set_status(WorkflowStatus.AWAITING_REVIEW, f"review cycle {cycles} requested")
    return em.update(
        review_cycles=cycles,
        proposed_action=proposed,
        review_packet=packet,
        approval_status=ApprovalStatus.PENDING,
        workflow_status=WorkflowStatus.AWAITING_REVIEW,
        route_reason=f"{result.status} requires a human decision (review cycle {cycles}).",
    )


# ---- 9. human_review ⏸ ----------------------------------------------------------------------

_APPROVAL_STATUS = {
    ApprovalChoice.APPROVE: ApprovalStatus.APPROVED,
    ApprovalChoice.REJECT: ApprovalStatus.REJECTED,
    ApprovalChoice.REQUEST_INFORMATION: ApprovalStatus.INFORMATION_REQUESTED,
    ApprovalChoice.CORRECT_DATA: ApprovalStatus.CORRECTED,
}
_CYCLED = (ApprovalChoice.REQUEST_INFORMATION, ApprovalChoice.CORRECT_DATA)


def _refusal(exc: DecisionRejectedError) -> dict[str, str]:
    return {"code": exc.code, "message": exc.message}


def _recorded_decision(
    raw: Any, state: WorkflowState, ctx: WorkerContext, packet: dict[str, Any]
) -> ApprovalDecision:
    """Second line of defence: re-validate the service-recorded decision inside the graph."""
    try:
        decision = ApprovalDecision.model_validate(raw)
    except ValidationError:
        raise DecisionRejectedError(
            "SCHEMA", "resume value is not a recorded ApprovalDecision"
        ) from None
    if decision.workflow_id != state.get("workflow_id"):
        raise DecisionRejectedError("SCHEMA", "decision belongs to another workflow")
    if ctx.decisions is not None and ctx.decisions.get(decision.decision_id) != decision:
        raise DecisionRejectedError(
            "UNRECORDED", "decision was not recorded by the service before resume"
        )
    approval.validate_decision(
        approval.decision_input_of(decision),
        packet=packet,
        registry=ctx.reviewers,
        rules=ctx.rules,
        workflow_id=decision.workflow_id,
        now=decision.created_at,
        current_invoice=state.get("raw_invoice"),
    )
    return decision


@audited_node("human_review")
def human_review(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    # NOTHING with side effects before the first interrupt(): the node re-runs from here on
    # every resume (CLAUDE.md rule 6). Refusal events are keyed by attempt index, so re-runs
    # do not duplicate them.
    ctx = runtime.context
    packet: dict[str, Any] = dict(_require(state, "review_packet", "human_review"))
    refusals = 0
    while True:
        raw = interrupt(packet)
        try:
            decision = _recorded_decision(raw, state, ctx, packet)
            break
        except DecisionRejectedError as exc:
            refusals += 1
            ctx.audit.record(
                workflow_id=state["workflow_id"],
                event_type=AuditEventType.DECISION_REFUSED,
                actor=SYSTEM_ACTOR,
                payload={"code": exc.code, "message": exc.message, "where": "graph"},
                correlation_id=state.get("correlation_id") or state["workflow_id"],
                dedupe_key=node_call(state, runtime, "human_review").key(f"refused:{refusals}"),
            )
            packet = {**packet, "error": _refusal(exc)}

    _, em = _begin(state, runtime, "human_review")
    em.event(
        AuditEventType.DECISION_APPLIED,
        {
            "decision_id": decision.decision_id,
            "decision": decision.decision,
            "review_cycle": decision.review_cycle,
        },
        actor=f"human:{decision.reviewer_id}",
        dedupe_key=f"{em.call.workflow_id}:decision_applied:{decision.decision_id}",
    )
    update: dict[str, Any] = {
        "decision": decision,
        "approval_status": _APPROVAL_STATUS[decision.decision],
        "review_packet": packet,
    }
    cycles = state.get("review_cycles") or 0
    if decision.decision in _CYCLED and cycles >= ctx.rules.review.max_review_cycles:
        return em.update(
            update,
            error=WorkflowError(
                code="MAX_REVIEW_CYCLES",
                message=(
                    f"{decision.decision} after {cycles} review cycles "
                    f"(limit {ctx.rules.review.max_review_cycles})"
                ),
                node="human_review",
                retryable=False,
            ),
            route_reason="The review-cycle limit is reached; the case cannot be re-evaluated.",
        )
    if decision.decision is ApprovalChoice.CORRECT_DATA:
        raw_invoice = _require(state, "raw_invoice", "human_review")
        version = (state.get("invoice_version") or 1) + 1
        em.event(
            AuditEventType.INVOICE_CORRECTED,
            {
                "decision_id": decision.decision_id,
                "invoice_version": version,
                "changes": approval.describe_corrections(
                    raw_invoice, decision.corrections, ctx.rules
                ),
            },
            actor=f"human:{decision.reviewer_id}",
        )
        em.set_status(WorkflowStatus.IN_PROGRESS, "invoice corrected; re-evaluating")
        return em.update(
            update,
            raw_invoice=approval.apply_corrections(raw_invoice, decision.corrections, ctx.rules),
            invoice_version=version,
            workflow_status=WorkflowStatus.IN_PROGRESS,
            route_reason=f"Invoice corrected to version {version}; re-evaluating from validation.",
        )
    if decision.decision is ApprovalChoice.REQUEST_INFORMATION:
        em.event(
            AuditEventType.INFORMATION_REQUESTED,
            {"decision_id": decision.decision_id, "requested": decision.reason},
            actor=f"human:{decision.reviewer_id}",
        )
        em.set_status(WorkflowStatus.AWAITING_INFORMATION, "information requested")
        return em.update(
            update,
            workflow_status=WorkflowStatus.AWAITING_INFORMATION,
            route_reason="Information requested; paused until a reviewer provides it.",
        )
    em.set_status(WorkflowStatus.IN_PROGRESS, f"decision {decision.decision} applied")
    return em.update(
        update,
        workflow_status=WorkflowStatus.IN_PROGRESS,
        route_reason=f"Reviewer decision {decision.decision} applied.",
    )


# ---- 10. await_information ⏸ ----------------------------------------------------------------


def _provided_information(raw: Any, ctx: WorkerContext) -> InformationProvided:
    try:
        submitted = InformationProvided.model_validate(raw)
    except ValidationError:
        raise DecisionRejectedError(
            "SCHEMA", "resume value is not an InformationProvided record"
        ) from None
    return approval.validate_information(
        {"actor_id": submitted.actor_id, "note": submitted.note},
        registry=ctx.reviewers,
        now=submitted.provided_at,
    )


@audited_node("await_information")
def await_information(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    # NOTHING with side effects before the first interrupt() (CLAUDE.md rule 6).
    ctx = runtime.context
    decision = _require(state, "decision", "await_information")
    request: dict[str, Any] = {
        "type": "AWAITING_INFORMATION",
        "workflow_id": state.get("workflow_id"),
        "review_cycle": state.get("review_cycles") or 0,
        "requested": decision.reason,
        "requested_by": decision.reviewer_id,
        "error": None,
    }
    refusals = 0
    while True:
        raw = interrupt(request)
        try:
            info = _provided_information(raw, ctx)
            break
        except DecisionRejectedError as exc:
            refusals += 1
            ctx.audit.record(
                workflow_id=state["workflow_id"],
                event_type=AuditEventType.DECISION_REFUSED,
                actor=SYSTEM_ACTOR,
                payload={"code": exc.code, "message": exc.message, "where": "graph"},
                correlation_id=state.get("correlation_id") or state["workflow_id"],
                dedupe_key=node_call(state, runtime, "await_information").key(
                    f"refused:{refusals}"
                ),
            )
            request = {**request, "error": _refusal(exc)}

    _, em = _begin(state, runtime, "await_information")
    em.event(
        AuditEventType.INFORMATION_PROVIDED,
        {"note_length": len(info.note), "review_cycle": request["review_cycle"]},
        actor=f"human:{info.actor_id}",
    )
    em.set_status(WorkflowStatus.IN_PROGRESS, "information provided; re-evaluating")
    return em.update(
        information=[*(state.get("information") or []), info],
        workflow_status=WorkflowStatus.IN_PROGRESS,
        route_reason="Information provided; re-evaluating from validation against current records.",
    )


# ---- 11. execute_approved_action --------------------------------------------------------


@audited_node("execute_approved_action")
def execute_approved_action(
    state: WorkflowState, runtime: Runtime[WorkerContext]
) -> dict[str, Any]:
    ctx, em = _begin(state, runtime, "execute_approved_action")
    # §31.3 guard FIRST, every time: a failure never reaches the action store.
    violation = execution.guard_violation(state, ctx)
    if violation is not None:
        return em.update(
            execution_result=ExecutionResult(
                outcome="GUARD_VIOLATION",
                action_id=None,
                action_type=None,
                idempotency_key=None,
                status=None,
                external_ref=None,
                attempts=0,
                error=violation,
            ),
            error=WorkflowError(
                code="APPROVAL_GUARD_VIOLATION",
                message=violation,
                node="execute_approved_action",
                retryable=False,
            ),
            route_reason=f"Execution refused by the approval guard: {violation}.",
        )
    if ctx.executor is None:
        raise ConfigError("execute_approved_action: no ActionExecutor in WorkerContext")
    # §31.7 stale evidence (R-14): re-read the PO before claiming anything.
    stale = _stale_evidence(state, ctx, em)
    if stale is not None:
        return stale
    result = ctx.executor.execute(state, ctx, call=em.call)
    update: dict[str, Any] = {"execution_result": result}
    if result.outcome == "FAILED":
        update["error"] = WorkflowError(
            code="ACTION_FAILED",
            message=result.error or "the simulated AP system did not accept the invoice",
            node="execute_approved_action",
            retryable=False,
        )
        reason = "The simulated action failed and is known not to have taken effect."
    elif result.outcome == "UNKNOWN":
        em.set_status(WorkflowStatus.ACTION_UNKNOWN, "action outcome unknown")
        update["workflow_status"] = WorkflowStatus.ACTION_UNKNOWN
        reason = "The action outcome is unknown; an operator must reconcile it."
    elif result.outcome == "DUPLICATE_PREVENTED":
        reason = f"Already accepted as {result.external_ref}; duplicate execution prevented."
    else:
        reason = (
            f"Invoice accepted for processing (simulated, not a payment): {result.external_ref}."
        )
    return em.update(update, route_reason=reason)


def _stale_evidence(
    state: WorkflowState, ctx: WorkerContext, em: _Emitter
) -> dict[str, Any] | None:
    result = _require(state, "reconciliation_result", "execute_approved_action")
    invoice = _require(state, "invoice", "execute_approved_action")
    lookup = ctx.po_repo.get(invoice.po_id)  # transient errors propagate to the RetryPolicy
    current = lookup.version if lookup.found else None
    if current == result.po_version:
        return None
    decision = state.get("decision")
    em.event(
        AuditEventType.APPROVAL_VOIDED,
        {
            "old_version": result.po_version,
            "new_version": current,
            "po_id": invoice.po_id,
            "decision_id": decision.decision_id if decision is not None else None,
        },
    )
    return em.update(
        execution_result=ExecutionResult(
            outcome="STALE_EVIDENCE",
            action_id=None,
            action_type=None,
            idempotency_key=None,
            status=None,
            external_ref=None,
            attempts=0,
            error=f"PO version changed from {result.po_version} to {current}",
        ),
        approval_status=ApprovalStatus.VOIDED,
        decision=None,
        route_reason=(
            f"The PO changed after review (version {result.po_version} → {current}); the "
            "approval is void and the case is re-reconciled."
        ),
    )


# ---- 12. await_action_reconciliation ⏸ ---------------------------------------------------


@audited_node("await_action_reconciliation")
def await_action_reconciliation(
    state: WorkflowState, runtime: Runtime[WorkerContext]
) -> dict[str, Any]:
    # NOTHING with side effects before interrupt(). The resume value is only a nudge: the
    # actions table is the source of truth and is re-read after every resume (§31.6).
    ctx = runtime.context
    execution_ = _require(state, "execution_result", "await_action_reconciliation")
    if ctx.executor is None:
        raise ConfigError("await_action_reconciliation: no ActionExecutor in WorkerContext")
    request = {
        "type": "ACTION_OUTCOME_UNKNOWN",
        "workflow_id": state.get("workflow_id"),
        "action_id": execution_.action_id,
        "idempotency_key": execution_.idempotency_key,
    }
    while True:
        interrupt(request)
        row = ctx.executor.store.get_by_key(execution_.idempotency_key)
        if row is not None and row.status in (ActionStatus.SUCCEEDED, ActionStatus.FAILED):
            break

    _, em = _begin(state, runtime, "await_action_reconciliation")
    succeeded = row.status is ActionStatus.SUCCEEDED
    update: dict[str, Any] = {
        "execution_result": ExecutionResult(
            outcome="EXECUTED" if succeeded else "FAILED",
            action_id=row.action_id,
            action_type=row.action_type,
            idempotency_key=row.idempotency_key,
            status=row.status,
            external_ref=row.external_ref,
            attempts=row.attempts,
            error=row.last_error,
        ),
        "workflow_status": WorkflowStatus.IN_PROGRESS,
    }
    em.set_status(WorkflowStatus.IN_PROGRESS, f"action reconciled as {row.status}")
    if succeeded:
        reason = f"The action was confirmed as executed ({row.external_ref})."
    elif row.attempts < ctx.rules.execution.max_action_attempts:
        reason = "The action was confirmed not executed; trying again."
    else:
        update["error"] = WorkflowError(
            code="ACTION_FAILED",
            message=f"action not executed after {row.attempts} attempt(s)",
            node="await_action_reconciliation",
            retryable=False,
        )
        reason = "The action was confirmed not executed and no attempts remain."
    return em.update(update, route_reason=reason)


# ---- 13. write_audit_event ------------------------------------------------------------------


@audited_node("write_audit_event")
def write_audit_event(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    ctx, em = _begin(state, runtime, "write_audit_event")
    result = state.get("reconciliation_result")
    decision = state.get("decision")
    execution = state.get("execution_result")
    investigation = state.get("investigation")
    em.event(
        AuditEventType.CASE_OUTCOME,
        {
            "reconciliation_status": result.status if result else None,
            "discrepancy_ids": [d.discrepancy_id for d in result.discrepancies] if result else [],
            "decision_id": decision.decision_id if decision else None,
            "decision": decision.decision if decision else None,
            "execution": execution.model_dump(mode="json") if execution else None,
            "invoice_version": state.get("invoice_version"),
            "rules_version": ctx.rules.rules_version,
            "prompt_version": (
                investigation.prompt_version
                if investigation
                else ctx.rules.investigation.prompt_version
            ),
        },
    )
    return em.update(route_reason="Case outcome recorded; completing the workflow.")


# ---- 14. complete_workflow ----------------------------------------------------------------


def terminal_status(state: WorkflowState) -> WorkflowStatus:
    """§25.2: never guess a terminal status."""
    execution = state.get("execution_result")
    if execution is not None and execution.outcome in ("EXECUTED", "DUPLICATE_PREVENTED"):
        return WorkflowStatus.ACCEPTED
    decision = state.get("decision")
    if decision is not None and decision.decision is ApprovalChoice.REJECT:
        return WorkflowStatus.REJECTED
    result = state.get("reconciliation_result")
    if result is not None and result.status is ReconciliationStatus.MATCHED:
        return WorkflowStatus.RECONCILED
    raise ValueError("cannot determine a terminal status from the current state")


@audited_node("complete_workflow")
def complete_workflow(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    _, em = _begin(state, runtime, "complete_workflow")
    status = terminal_status(state)
    em.set_status(status, "workflow completed")
    em.event(AuditEventType.WORKFLOW_COMPLETED, {"status": status})
    return em.update(workflow_status=status, route_reason=f"Workflow completed as {status}.")


# ---- 15. handle_failure ---------------------------------------------------------------------


@audited_node("handle_failure")
def handle_failure(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
    _, em = _begin(state, runtime, "handle_failure")
    error = state.get("error")
    code = error.code if error else "UNKNOWN_FAILURE"
    status = WorkflowStatus.INVALID if code == "INVALID_INPUT" else WorkflowStatus.FAILED
    em.set_status(status, f"workflow failed: {code}")
    if error is not None:
        em.case_fields(last_error=f"{error.code}: {error.message}"[:300])
    em.event(
        AuditEventType.WORKFLOW_FAILED,
        {"status": status, "error_code": code, "message": error.message if error else None},
    )
    return em.update(workflow_status=status, route_reason=f"Workflow ended as {status} ({code}).")
