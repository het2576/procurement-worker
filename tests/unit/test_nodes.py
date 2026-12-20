"""T2.2: node functions called directly with a hand-built Runtime."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from procurement_worker import nodes
from procurement_worker.audit import AuditEventType
from procurement_worker.models import (
    ApprovalStatus,
    InvestigationStatus,
    ReconciliationStatus,
    WorkflowStatus,
)
from procurement_worker.state import WorkerContext, WorkflowState
from tests.support import initial_state, invoice_payload, make_ctx, runtime_for


@pytest.fixture
def ctx(tmp_path: Path) -> WorkerContext:
    return make_ctx(tmp_path)


def _apply(state: WorkflowState, update: dict[str, Any]) -> WorkflowState:
    merged: dict[str, Any] = {**state, **update}
    merged["audit_event_ids"] = [
        *state.get("audit_event_ids", []),
        *update.get("audit_event_ids", []),
    ]
    return merged  # type: ignore[return-value]


def _through_classify(name: str, ctx: WorkerContext) -> WorkflowState:
    state = initial_state(name)
    for node in (
        nodes.intake_invoice,
        nodes.validate_invoice,
        nodes.fetch_purchase_order,
        nodes.validate_purchase_order,
        nodes.reconcile_records,
        nodes.classify_result,
    ):
        state = _apply(state, node(state, runtime_for(ctx)))
    return state


def test_intake_sets_initial_fields(ctx: WorkerContext) -> None:
    update = nodes.intake_invoice(initial_state("1024"), runtime_for(ctx))
    assert update["workflow_status"] is WorkflowStatus.IN_PROGRESS
    assert update["invoice_version"] == 1
    assert update["review_cycles"] == 0
    assert update["approval_status"] is ApprovalStatus.NOT_REQUIRED
    assert update["route_reason"]
    assert len(update["audit_event_ids"]) == 3  # started, workflow_started, completed


def test_validate_clears_downstream_on_corrected_payload(ctx: WorkerContext) -> None:
    state = _through_classify("1024", ctx)
    assert state["reconciliation_result"] is not None
    corrected = _apply(state, {"invoice_version": 2, "raw_invoice": invoice_payload("1040")})
    update = nodes.validate_invoice(corrected, runtime_for(ctx))
    for field in nodes.DOWNSTREAM_FIELDS:
        assert field in update and update[field] is None, field
    assert update["invoice"].invoice_id == "INV-1040"


def test_fetch_missing_po(ctx: WorkerContext) -> None:
    state = initial_state("1027")
    state = _apply(state, nodes.validate_invoice(state, runtime_for(ctx)))
    update = nodes.fetch_purchase_order(state, runtime_for(ctx))
    assert update["po_lookup"].found is False
    assert update["purchase_order"] is None
    assert update["reconciliation_result"].status is ReconciliationStatus.PO_NOT_FOUND


def test_classify_statuses(ctx: WorkerContext) -> None:
    assert (
        _through_classify("1024", ctx)["reconciliation_result"].status  # type: ignore[union-attr]
        is ReconciliationStatus.DISCREPANCY
    )
    assert (
        _through_classify("1040", ctx)["reconciliation_result"].status  # type: ignore[union-attr]
        is ReconciliationStatus.MATCHED
    )


def test_investigation_disabled_writes_only_investigation(ctx: WorkerContext) -> None:
    state = _through_classify("1024", ctx)
    update = nodes.investigate_discrepancy(state, runtime_for(ctx))
    assert set(update) == {"investigation", "route_reason", "audit_event_ids"}
    assert update["investigation"].status is InvestigationStatus.DISABLED


def test_route_for_review(ctx: WorkerContext) -> None:
    state = _through_classify("1024", ctx)
    update = nodes.route_for_review(state, runtime_for(ctx))
    assert update["review_cycles"] == 1
    assert update["workflow_status"] is WorkflowStatus.AWAITING_REVIEW
    assert update["approval_status"] is ApprovalStatus.PENDING
    packet = update["review_packet"]
    assert set(packet) == {
        "type",
        "workflow_id",
        "review_cycle",
        "case",
        "reconciliation_status",
        "summary",
        "discrepancies",
        "investigation",
        "proposed_action",
        "allowed_decisions",
        "instructions",
        "error",
    }
    assert packet["review_cycle"] == 1
    assert packet["proposed_action"]["action_type"] == "ACCEPT_FOR_PROCESSING"


def test_complete_matched(ctx: WorkerContext) -> None:
    state = _through_classify("1040", ctx)
    update = nodes.complete_workflow(state, runtime_for(ctx))
    assert update["workflow_status"] is WorkflowStatus.RECONCILED
    types = [e.event_type for e in ctx.audit.list_events("wf-test")]
    assert AuditEventType.WORKFLOW_COMPLETED in types


def test_terminal_status_never_guesses(ctx: WorkerContext) -> None:
    state = _through_classify("1024", ctx)
    with pytest.raises(ValueError):
        nodes.terminal_status(state)


def test_every_node_sets_route_reason(ctx: WorkerContext) -> None:
    state = _through_classify("1024", ctx)
    for node in (nodes.investigate_discrepancy, nodes.route_for_review, nodes.write_audit_event):
        update = node(state, runtime_for(ctx))
        assert update["route_reason"], node
        state = _apply(state, update)


def test_reset_downstream_scopes() -> None:
    assert set(nodes.reset_downstream("validate_invoice")) == set(nodes.DOWNSTREAM_FIELDS)
    assert "po_lookup" not in nodes.reset_downstream("fetch_purchase_order")
    with pytest.raises(ValueError):
        nodes.reset_downstream("classify_result")
