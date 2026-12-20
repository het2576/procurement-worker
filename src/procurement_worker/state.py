"""WorkflowState, WorkerContext, checkpoint type allowlist.

Graph state carries IDs, typed results and statuses only. Clients, connections, settings
and secrets are injected per invocation through ``WorkerContext`` (``runtime.context``),
which is never checkpointed.

Where the PRD §9.4 suggested state fields live (PRD §27):

| PRD field | v1.1 location | Note |
|---|---|---|
| invoice, purchase_order, validation_errors, reconciliation_result, proposed_action, approval_status, execution_result, workflow_status, error, audit_event_ids, workflow_id, intake_id | same name | — |
| discrepancies | reconciliation_result.discrepancies | single source; no duplication |
| investigation_summary | investigation.summary | outcome also carries status, label, metadata |
| reviewer_id, review_reason | decision.reviewer_id, decision.reason | full decision record kept |
| retry_count | node_failed audit events (attempt numbers); execution_result.attempts | kept out of state so it cannot drift |
"""  # noqa: E501

from __future__ import annotations

import operator
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Annotated, Any, TypedDict

from pydantic import BaseModel

from procurement_worker.models import (
    ActionStatus,
    ActionType,
    ApprovalChoice,
    ApprovalDecision,
    ApprovalStatus,
    CheckId,
    CheckOutcome,
    ComparisonOutcome,
    DataCorrection,
    Discrepancy,
    DiscrepancyCode,
    EvidenceRef,
    ExecutionResult,
    FactStatement,
    FieldComparison,
    Hypothesis,
    InformationProvided,
    InvestigationOutcome,
    InvestigationStatus,
    InvestigationSummary,
    Invoice,
    InvoiceLineItem,
    POLookup,
    POStatus,
    ProposedAction,
    PurchaseOrder,
    PurchaseOrderLineItem,
    ReconciliationResult,
    ReconciliationStatus,
    Severity,
    ValidationIssue,
    WorkflowError,
    WorkflowStatus,
)

if TYPE_CHECKING:
    from procurement_worker.audit import AuditLog
    from procurement_worker.config import ReviewerRegistry, RulesConfig, Settings
    from procurement_worker.repository import PurchaseOrderRepository


class WorkflowState(TypedDict, total=False):
    workflow_id: str
    intake_id: str
    correlation_id: str
    raw_invoice: dict[str, Any]  # current payload version; the original stays in `intakes`
    invoice_version: int  # 1 = as received; +1 per CORRECT_DATA
    invoice: Invoice | None
    validation_errors: list[ValidationIssue]
    po_lookup: POLookup | None
    purchase_order: PurchaseOrder | None
    comparison: ComparisonOutcome | None
    reconciliation_result: ReconciliationResult | None
    investigation: InvestigationOutcome | None
    proposed_action: ProposedAction | None
    review_packet: dict[str, Any] | None  # JSON-safe; also the interrupt payload
    review_cycles: int
    approval_status: ApprovalStatus
    decision: ApprovalDecision | None
    information: list[InformationProvided]
    execution_result: ExecutionResult | None
    workflow_status: WorkflowStatus
    route_reason: str | None
    error: WorkflowError | None
    audit_event_ids: Annotated[list[str], operator.add]


@dataclass(frozen=True)
class WorkerContext:
    """Dependencies injected per invocation via ``Runtime``; never checkpointed."""

    settings: Settings
    rules: RulesConfig
    reviewers: ReviewerRegistry
    po_repo: PurchaseOrderRepository
    audit: AuditLog
    clock: Callable[[], datetime]  # timezone-aware UTC
    workflows: Any = None  # repository.WorkflowRepository (T3.3)
    decisions: Any = None  # repository.DecisionRepository (T3.3)
    investigator: Any = None  # investigation.Investigator (T4.3)
    executor: Any = None  # execution.ActionExecutor (T3.6)


# Every Pydantic model and enum that can appear in WorkflowState, directly or nested.
CHECKPOINT_TYPES: tuple[type[BaseModel] | type[Enum], ...] = (
    # source records
    Invoice,
    InvoiceLineItem,
    PurchaseOrder,
    PurchaseOrderLineItem,
    POStatus,
    ValidationIssue,
    POLookup,
    # reconciliation
    ComparisonOutcome,
    FieldComparison,
    EvidenceRef,
    Discrepancy,
    CheckId,
    CheckOutcome,
    DiscrepancyCode,
    Severity,
    ReconciliationResult,
    ReconciliationStatus,
    # investigation
    InvestigationOutcome,
    InvestigationStatus,
    InvestigationSummary,
    FactStatement,
    Hypothesis,
    # approval
    ProposedAction,
    ActionType,
    ApprovalStatus,
    ApprovalDecision,
    ApprovalChoice,
    DataCorrection,
    InformationProvided,
    # execution and workflow
    ExecutionResult,
    ActionStatus,
    WorkflowStatus,
    WorkflowError,
)


def checkpoint_allowlist() -> list[tuple[str, str]]:
    """``(module, qualname)`` pairs for ``JsonPlusSerializer(allowed_msgpack_modules=...)``."""
    return [(cls.__module__, cls.__qualname__) for cls in CHECKPOINT_TYPES]
