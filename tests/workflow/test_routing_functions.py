"""T2.3: pure routing functions (§26.3)."""

from __future__ import annotations

from typing import Any

import pytest

from procurement_worker import graph
from procurement_worker.models import ActionStatus, POLookup, ReconciliationResult, WorkflowError

INV = object()  # any non-None marker is enough for routing


def _result(status: str) -> ReconciliationResult:
    return ReconciliationResult(
        status=status,  # type: ignore[arg-type]
        invoice_id="I",
        po_id="P",
        po_version=1,
        currency="INR",
        checks=[],
        discrepancies=[],
        requires_human_review=status != "MATCHED",
        summary="s",
        rules_version="r",
    )


def _lookup(found: bool) -> POLookup:
    return POLookup(found=found, po_id="P", raw={} if found else None, source=None, version=None)


ERR = WorkflowError(code="INVALID_INPUT", message="m", node="validate_invoice", retryable=False)


@pytest.mark.parametrize(
    ("fn", "state", "expected"),
    [
        (graph.route_after_validation, {"invoice": INV}, "fetch_purchase_order"),
        (
            graph.route_after_validation,
            {"invoice": None, "reconciliation_result": _result("INCOMPLETE_DATA")},
            "route_for_review",
        ),
        (graph.route_after_validation, {"invoice": None, "error": ERR}, "handle_failure"),
        (graph.route_after_fetch, {"po_lookup": _lookup(True)}, "validate_purchase_order"),
        (
            graph.route_after_fetch,
            {"po_lookup": _lookup(False), "reconciliation_result": _result("PO_NOT_FOUND")},
            "route_for_review",
        ),
        (graph.route_after_po_validation, {"purchase_order": INV}, "reconcile_records"),
        (
            graph.route_after_po_validation,
            {"purchase_order": None, "reconciliation_result": _result("BLOCKED")},
            "route_for_review",
        ),
        (
            graph.route_after_classification,
            {"reconciliation_result": _result("MATCHED")},
            "write_audit_event",
        ),
        (
            graph.route_after_classification,
            {"reconciliation_result": _result("DISCREPANCY")},
            "investigate_discrepancy",
        ),
        (
            graph.route_after_classification,
            {"reconciliation_result": _result("BLOCKED")},
            "investigate_discrepancy",
        ),
        (
            graph.route_after_classification,
            {"reconciliation_result": _result("INCOMPLETE_DATA")},
            "route_for_review",
        ),
    ],
)
def test_routes(fn: Any, state: dict[str, Any], expected: str) -> None:
    assert fn(state) == expected


@pytest.mark.parametrize(
    ("fn", "state"),
    [
        (graph.route_after_validation, {}),
        (graph.route_after_validation, {"reconciliation_result": _result("BLOCKED")}),
        (graph.route_after_fetch, {}),
        (graph.route_after_fetch, {"po_lookup": _lookup(False)}),
        (graph.route_after_po_validation, {}),
        (graph.route_after_classification, {}),
        (graph.route_after_classification, {"reconciliation_result": _result("PO_NOT_FOUND")}),
    ],
)
def test_impossible_states_raise(fn: Any, state: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        fn(state)


def _decision(choice: str) -> Any:
    from datetime import UTC, datetime

    from procurement_worker.models import ApprovalDecision

    return ApprovalDecision(
        decision_id="d",
        workflow_id="wf",
        review_cycle=1,
        reviewer_id="dev.reviewer",
        decision=choice,  # type: ignore[arg-type]
        reason="r" * 10,
        corrections=[],
        created_at=datetime(2026, 12, 19, tzinfo=UTC),
    )


LIMIT = WorkflowError(code="MAX_REVIEW_CYCLES", message="m", node="human_review", retryable=False)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"decision": _decision("APPROVE")}, "execute_approved_action"),
        ({"decision": _decision("REJECT")}, "write_audit_event"),
        ({"decision": _decision("REQUEST_INFORMATION")}, "await_information"),
        ({"decision": _decision("CORRECT_DATA")}, "validate_invoice"),
        ({"decision": _decision("REQUEST_INFORMATION"), "error": LIMIT}, "handle_failure"),
        ({"decision": _decision("CORRECT_DATA"), "error": LIMIT}, "handle_failure"),
        ({"decision": _decision("REJECT"), "error": LIMIT}, "write_audit_event"),
    ],
)
def test_route_after_review(state: dict[str, Any], expected: str) -> None:
    assert graph.route_after_review(state) == expected  # type: ignore[arg-type]


def test_route_after_review_without_decision_raises() -> None:
    with pytest.raises(ValueError):
        graph.route_after_review({})  # type: ignore[typeddict-item]


def _execution(outcome: str) -> Any:
    from procurement_worker.models import ExecutionResult

    return ExecutionResult(
        outcome=outcome,  # type: ignore[arg-type]
        action_id=None,
        action_type=None,
        idempotency_key=None,
        status=None,
        external_ref=None,
        attempts=0,
        error=None,
    )


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("EXECUTED", "write_audit_event"),
        ("DUPLICATE_PREVENTED", "write_audit_event"),
        ("FAILED", "handle_failure"),
        ("GUARD_VIOLATION", "handle_failure"),
        ("UNKNOWN", "await_action_reconciliation"),
        ("STALE_EVIDENCE", "fetch_purchase_order"),
    ],
)
def test_route_after_execution(outcome: str, expected: str) -> None:
    state = {"execution_result": _execution(outcome)}
    assert graph.route_after_execution(state) == expected  # type: ignore[arg-type]


def test_route_after_execution_without_result_raises() -> None:
    with pytest.raises(ValueError):
        graph.route_after_execution({})  # type: ignore[typeddict-item]


def _reconciled(status: str) -> Any:
    return _execution("EXECUTED" if status == "SUCCEEDED" else "FAILED").model_copy(
        update={"status": ActionStatus(status)}
    )


ACTION_FAILED = WorkflowError(
    code="ACTION_FAILED", message="m", node="await_action_reconciliation", retryable=False
)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"execution_result": _reconciled("SUCCEEDED")}, "write_audit_event"),
        ({"execution_result": _reconciled("FAILED")}, "execute_approved_action"),
        ({"execution_result": _reconciled("FAILED"), "error": ACTION_FAILED}, "handle_failure"),
    ],
)
def test_route_after_action_reconciliation(state: dict[str, Any], expected: str) -> None:
    assert graph.route_after_action_reconciliation(state) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize("status", ["UNKNOWN", "PENDING"])
def test_route_after_action_reconciliation_rejects_unsettled(status: str) -> None:
    with pytest.raises(ValueError):
        graph.route_after_action_reconciliation({"execution_result": _reconciled(status)})  # type: ignore[typeddict-item]
