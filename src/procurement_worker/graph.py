"""Graph assembly, routing functions, checkpointer factory (PRD §26).

Routing functions are pure: they read typed state only and raise ``ValueError`` on a
state they do not expect, rather than choosing a default. Every conditional edge is
registered with an explicit path map so the rendered graph shows every destination.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Literal

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import RetryPolicy

from procurement_worker import nodes
from procurement_worker.errors import TransientError
from procurement_worker.models import ActionStatus, ApprovalChoice, ReconciliationStatus
from procurement_worker.state import WorkerContext, WorkflowState, checkpoint_allowlist

# §26.4 rule 5 / §33.2: bounded retries with backoff + jitter, transient errors only.
NODE_RETRY_POLICY = RetryPolicy(
    max_attempts=3,
    initial_interval=0.2,
    backoff_factor=2.0,
    max_interval=2.0,
    jitter=True,
    retry_on=TransientError,
)


# ---- Routing functions (§26.3) -------------------------------------------------------------


def route_after_validation(
    state: WorkflowState,
) -> Literal["fetch_purchase_order", "route_for_review", "handle_failure"]:
    if state.get("invoice") is not None:
        return "fetch_purchase_order"
    result = state.get("reconciliation_result")
    if result is not None and result.status is ReconciliationStatus.INCOMPLETE_DATA:
        return "route_for_review"
    error = state.get("error")
    if error is not None and error.code == "INVALID_INPUT":
        return "handle_failure"
    raise ValueError("route_after_validation: no invoice, no INCOMPLETE_DATA result, no error")


def route_after_fetch(
    state: WorkflowState,
) -> Literal["validate_purchase_order", "route_for_review"]:
    lookup = state.get("po_lookup")
    if lookup is None:
        raise ValueError("route_after_fetch: no po_lookup in state")
    if lookup.found:
        return "validate_purchase_order"
    result = state.get("reconciliation_result")
    if result is None or result.status is not ReconciliationStatus.PO_NOT_FOUND:
        raise ValueError("route_after_fetch: PO not found but no PO_NOT_FOUND result")
    return "route_for_review"


def route_after_po_validation(
    state: WorkflowState,
) -> Literal["reconcile_records", "route_for_review"]:
    if state.get("purchase_order") is not None:
        return "reconcile_records"
    result = state.get("reconciliation_result")
    if result is None or result.status is not ReconciliationStatus.BLOCKED:
        raise ValueError("route_after_po_validation: no PO and no BLOCKED result")
    return "route_for_review"


def route_after_classification(
    state: WorkflowState,
) -> Literal["write_audit_event", "investigate_discrepancy", "route_for_review"]:
    result = state.get("reconciliation_result")
    if result is None:
        raise ValueError("route_after_classification: no reconciliation_result")
    if result.status is ReconciliationStatus.MATCHED:
        return "write_audit_event"
    if result.status in (ReconciliationStatus.DISCREPANCY, ReconciliationStatus.BLOCKED):
        return "investigate_discrepancy"
    if result.status is ReconciliationStatus.INCOMPLETE_DATA:
        return "route_for_review"
    raise ValueError(f"route_after_classification: unexpected status {result.status}")


ReviewRoute = Literal[
    "execute_approved_action",
    "write_audit_event",
    "await_information",
    "validate_invoice",
    "handle_failure",
]


def route_after_review(state: WorkflowState) -> ReviewRoute:
    """§26.3. ``human_review`` marks the review-cycle limit as ``error.code ==
    MAX_REVIEW_CYCLES`` (it holds the rules), keeping this function pure on state."""
    decision = state.get("decision")
    if decision is None:
        raise ValueError("route_after_review: no decision in state")
    error = state.get("error")
    if (
        error is not None
        and error.code == "MAX_REVIEW_CYCLES"
        and decision.decision in (ApprovalChoice.REQUEST_INFORMATION, ApprovalChoice.CORRECT_DATA)
    ):
        return "handle_failure"
    if decision.decision is ApprovalChoice.APPROVE:
        return "execute_approved_action"
    if decision.decision is ApprovalChoice.REJECT:
        return "write_audit_event"
    if decision.decision is ApprovalChoice.REQUEST_INFORMATION:
        return "await_information"
    if decision.decision is ApprovalChoice.CORRECT_DATA:
        return "validate_invoice"
    raise ValueError(f"route_after_review: unexpected decision {decision.decision}")


def route_after_execution(
    state: WorkflowState,
) -> Literal[
    "write_audit_event", "handle_failure", "await_action_reconciliation", "fetch_purchase_order"
]:
    execution = state.get("execution_result")
    if execution is None:
        raise ValueError("route_after_execution: no execution_result in state")
    if execution.outcome in ("EXECUTED", "DUPLICATE_PREVENTED"):
        return "write_audit_event"
    if execution.outcome == "UNKNOWN":
        return "await_action_reconciliation"
    if execution.outcome == "STALE_EVIDENCE":
        return "fetch_purchase_order"
    if execution.outcome in ("FAILED", "GUARD_VIOLATION"):
        return "handle_failure"
    raise ValueError(f"route_after_execution: unexpected outcome {execution.outcome}")


def route_after_action_reconciliation(
    state: WorkflowState,
) -> Literal["write_audit_event", "execute_approved_action", "handle_failure"]:
    """§26.3. ``await_action_reconciliation`` marks exhausted attempts as ``ACTION_FAILED``."""
    execution = state.get("execution_result")
    if execution is None or execution.status is None:
        raise ValueError("route_after_action_reconciliation: no reconciled action in state")
    if execution.status is ActionStatus.SUCCEEDED:
        return "write_audit_event"
    if execution.status is ActionStatus.FAILED:
        error = state.get("error")
        if error is not None and error.code == "ACTION_FAILED":
            return "handle_failure"
        return "execute_approved_action"
    raise ValueError(f"route_after_action_reconciliation: unexpected status {execution.status}")


# ---- Assembly --------------------------------------------------------------------------------


def build_graph(*, checkpointer: Any = None) -> CompiledStateGraph[Any, Any, Any, Any]:
    builder: StateGraph[Any, Any, Any, Any] = StateGraph(
        WorkflowState, context_schema=WorkerContext
    )
    for name, fn in (
        ("intake_invoice", nodes.intake_invoice),
        ("validate_invoice", nodes.validate_invoice),
        ("fetch_purchase_order", nodes.fetch_purchase_order),
        ("validate_purchase_order", nodes.validate_purchase_order),
        ("reconcile_records", nodes.reconcile_records),
        ("classify_result", nodes.classify_result),
        ("investigate_discrepancy", nodes.investigate_discrepancy),
        ("route_for_review", nodes.route_for_review),
        ("human_review", nodes.human_review),
        ("await_information", nodes.await_information),
        ("execute_approved_action", nodes.execute_approved_action),
        ("await_action_reconciliation", nodes.await_action_reconciliation),
        ("write_audit_event", nodes.write_audit_event),
        ("complete_workflow", nodes.complete_workflow),
        ("handle_failure", nodes.handle_failure),
    ):
        builder.add_node(name, fn, retry_policy=NODE_RETRY_POLICY)

    builder.add_edge(START, "intake_invoice")
    builder.add_edge("intake_invoice", "validate_invoice")
    builder.add_conditional_edges(
        "validate_invoice",
        route_after_validation,
        {
            "fetch_purchase_order": "fetch_purchase_order",
            "route_for_review": "route_for_review",
            "handle_failure": "handle_failure",
        },
    )
    builder.add_conditional_edges(
        "fetch_purchase_order",
        route_after_fetch,
        {
            "validate_purchase_order": "validate_purchase_order",
            "route_for_review": "route_for_review",
        },
    )
    builder.add_conditional_edges(
        "validate_purchase_order",
        route_after_po_validation,
        {"reconcile_records": "reconcile_records", "route_for_review": "route_for_review"},
    )
    builder.add_edge("reconcile_records", "classify_result")
    builder.add_conditional_edges(
        "classify_result",
        route_after_classification,
        {
            "write_audit_event": "write_audit_event",
            "investigate_discrepancy": "investigate_discrepancy",
            "route_for_review": "route_for_review",
        },
    )
    builder.add_edge("investigate_discrepancy", "route_for_review")
    builder.add_edge("route_for_review", "human_review")
    builder.add_conditional_edges(
        "human_review",
        route_after_review,
        {
            "execute_approved_action": "execute_approved_action",
            "write_audit_event": "write_audit_event",
            "await_information": "await_information",
            "validate_invoice": "validate_invoice",
            "handle_failure": "handle_failure",
        },
    )
    builder.add_edge("await_information", "validate_invoice")
    builder.add_conditional_edges(
        "execute_approved_action",
        route_after_execution,
        {
            "write_audit_event": "write_audit_event",
            "handle_failure": "handle_failure",
            "await_action_reconciliation": "await_action_reconciliation",
            "fetch_purchase_order": "fetch_purchase_order",
        },
    )
    builder.add_conditional_edges(
        "await_action_reconciliation",
        route_after_action_reconciliation,
        {
            "write_audit_event": "write_audit_event",
            "execute_approved_action": "execute_approved_action",
            "handle_failure": "handle_failure",
        },
    )
    builder.add_edge("write_audit_event", "complete_workflow")
    builder.add_edge("complete_workflow", END)
    builder.add_edge("handle_failure", END)
    return builder.compile(checkpointer=checkpointer)


def render_mermaid() -> str:
    """Mermaid text of the compiled graph (regenerate docs/graph.md with `graph`)."""
    return build_graph().get_graph().draw_mermaid()


def make_serializer() -> JsonPlusSerializer:
    """Checkpoint serializer that only deserialises the allowlisted state types (§35 note 2)."""
    return JsonPlusSerializer(allowed_msgpack_modules=checkpoint_allowlist())


def make_checkpointer(path: str | Path) -> SqliteSaver:
    """LangGraph ``SqliteSaver`` in its own file, separate from the worker DB (§35 note 15)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    return SqliteSaver(conn, serde=make_serializer())
