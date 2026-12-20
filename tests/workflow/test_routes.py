"""T2.4: end-to-end route tests for every status (Milestone 2 gate)."""

from __future__ import annotations

from pathlib import Path

from procurement_worker.audit import AuditEventType
from procurement_worker.models import ReconciliationStatus, WorkflowStatus
from procurement_worker.repository import FlakyPORepository, JsonFilePORepository
from tests.conftest import ROOT
from tests.support import copy_pos, make_ctx, run_case

HEAD = ["intake_invoice", "validate_invoice"]
TO_CLASSIFY = [
    *HEAD,
    "fetch_purchase_order",
    "validate_purchase_order",
    "reconcile_records",
    "classify_result",
]


def test_ac01_exact_match_reconciled(tmp_path: Path) -> None:
    final, _, path = run_case("1040", make_ctx(tmp_path))
    assert final["workflow_status"] is WorkflowStatus.RECONCILED
    assert final["reconciliation_result"].status is ReconciliationStatus.MATCHED
    assert path == [*TO_CLASSIFY, "write_audit_event", "complete_workflow"]
    assert "investigate_discrepancy" not in path and "route_for_review" not in path


def test_ac02_discrepancy_pauses_for_review(tmp_path: Path) -> None:
    final, _, path = run_case("1024", make_ctx(tmp_path))
    assert final["reconciliation_result"].status is ReconciliationStatus.DISCREPANCY
    assert final["workflow_status"] is WorkflowStatus.AWAITING_REVIEW
    assert path == [*TO_CLASSIFY, "investigate_discrepancy", "route_for_review", "human_review"]


def test_ac04_supplier_mismatch_blocked_and_reviewed(tmp_path: Path) -> None:
    final, _, path = run_case("1026", make_ctx(tmp_path))
    assert final["reconciliation_result"].status is ReconciliationStatus.BLOCKED
    assert final["workflow_status"] is WorkflowStatus.AWAITING_REVIEW
    assert path[-3:] == ["investigate_discrepancy", "route_for_review", "human_review"]
    assert "APPROVE" not in final["review_packet"]["allowed_decisions"]


def test_ac05_missing_po_not_fabricated(tmp_path: Path) -> None:
    final, _, path = run_case("1027", make_ctx(tmp_path))
    assert final["reconciliation_result"].status is ReconciliationStatus.PO_NOT_FOUND
    assert final.get("purchase_order") is None
    assert path == [*HEAD, "fetch_purchase_order", "route_for_review", "human_review"]


def test_ac06_invalid_input_fails_without_review(tmp_path: Path) -> None:
    final, events, path = run_case("1030", make_ctx(tmp_path))
    assert final["workflow_status"] is WorkflowStatus.INVALID
    assert final["validation_errors"][0].pointer == "/line_items/0/quantity"
    assert path == [*HEAD, "handle_failure"]
    assert AuditEventType.WORKFLOW_FAILED in [e.event_type for e in events]


def test_incomplete_routes_to_review(tmp_path: Path) -> None:
    final, _, path = run_case("1038", make_ctx(tmp_path))
    assert final["reconciliation_result"].status is ReconciliationStatus.INCOMPLETE_DATA
    assert path == [*HEAD, "route_for_review", "human_review"]


def test_invalid_po_blocked(tmp_path: Path) -> None:
    final, _, path = run_case("1037", make_ctx(tmp_path))
    assert final["reconciliation_result"].status is ReconciliationStatus.BLOCKED
    assert final["reconciliation_result"].discrepancies[0].code.value == "PO_INVALID"
    assert path[-2:] == ["route_for_review", "human_review"]


def test_transient_po_failures_are_retried(tmp_path: Path) -> None:
    repo = FlakyPORepository(JsonFilePORepository(copy_pos(tmp_path), source_root=ROOT), failures=2)
    final, events, _ = run_case("1040", make_ctx(tmp_path, po_repo=repo))
    assert final["workflow_status"] is WorkflowStatus.RECONCILED
    failed = [
        e
        for e in events
        if e.event_type is AuditEventType.NODE_FAILED
        and e.payload["node"] == "fetch_purchase_order"
    ]
    assert [e.payload["attempt"] for e in failed] == [1, 2]
    assert repo.calls == 3
