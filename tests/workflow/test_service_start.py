"""T3.3: WorkflowService.start — idempotent intake (AC-11), conflicts, duplicates, races."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from procurement_worker.audit import AuditEventType
from procurement_worker.errors import IntakeConflictError, WorkflowNotFoundError
from procurement_worker.models import DiscrepancyCode, ReconciliationStatus, WorkflowStatus
from procurement_worker.service import workflow_id_for
from tests.support import invoice_payload, make_service


def count(svc: Any, table: str) -> int:
    return int(svc.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def types(svc: Any, workflow_id: str) -> list[AuditEventType]:
    return [e.event_type for e in svc.events(workflow_id)]


def test_workflow_id_is_deterministic() -> None:
    assert workflow_id_for("abc") == workflow_id_for("abc")
    assert workflow_id_for("abc") != workflow_id_for("abd")
    assert workflow_id_for("abc").startswith("wf-")


def test_matched_invoice_reconciles_and_status_matches_state(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    res = svc.start("intake-1040", invoice_payload(1040))
    assert res.created
    assert res.status is WorkflowStatus.RECONCILED
    view = svc.get(res.workflow_id)
    state = svc.graph.get_state(svc.config(res.workflow_id)).values
    assert state["workflow_status"] is view.status
    assert view.reconciliation_result is not None
    assert view.reconciliation_result.status is ReconciliationStatus.MATCHED
    assert view.reconciliation_status == "MATCHED"


def test_ac11_duplicate_intake_is_ignored(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    payload = invoice_payload(1040)
    first = svc.start("intake-dup", payload)
    second = svc.start("intake-dup", payload)
    assert not second.created
    assert second.workflow_id == first.workflow_id
    assert count(svc, "intakes") == 1
    assert count(svc, "workflows") == 1
    seen = types(svc, first.workflow_id)
    assert seen.count(AuditEventType.WORKFLOW_STARTED) == 1
    assert seen.count(AuditEventType.DUPLICATE_INTAKE_IGNORED) == 1


def test_same_intake_with_different_payload_is_rejected(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    first = svc.start("intake-x", invoice_payload(1040))
    with pytest.raises(IntakeConflictError):
        svc.start("intake-x", invoice_payload(1024))
    assert count(svc, "workflows") == 1
    assert AuditEventType.INTAKE_CONFLICT_REJECTED in types(svc, first.workflow_id)


def test_same_invoice_under_new_intake_is_blocked_as_duplicate(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    first = svc.start("intake-a", invoice_payload(1040))
    second = svc.start("intake-b", invoice_payload(1040))
    assert second.created and second.workflow_id != first.workflow_id
    result = svc.get(second.workflow_id).reconciliation_result
    assert result is not None
    assert result.status is ReconciliationStatus.BLOCKED
    codes = {d.code for d in result.discrepancies}
    assert DiscrepancyCode.DUPLICATE_INVOICE in codes
    assert svc.get(second.workflow_id).status is WorkflowStatus.AWAITING_REVIEW


def test_concurrent_starts_create_exactly_one_workflow(tmp_path: Path) -> None:
    services = [make_service(tmp_path) for _ in range(2)]
    barrier = threading.Barrier(2)
    results: list[Any] = []
    errors: list[BaseException] = []

    def run(svc: Any) -> None:
        barrier.wait()
        try:
            results.append(svc.start("intake-race", invoice_payload(1040)))
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(s,)) for s in services]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert sorted(r.created for r in results) == [False, True]
    assert count(services[0], "workflows") == 1
    assert len({r.workflow_id for r in results}) == 1


def test_unknown_workflow_raises(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    with pytest.raises(WorkflowNotFoundError):
        svc.get("wf-missing")
    with pytest.raises(WorkflowNotFoundError):
        svc.events("wf-missing")


def test_events_are_ordered_and_start_with_workflow_started(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    res = svc.start("intake-order", invoice_payload(1024))
    seen = types(svc, res.workflow_id)
    assert seen[:2] == [AuditEventType.NODE_STARTED, AuditEventType.WORKFLOW_STARTED]
    assert AuditEventType.REVIEW_REQUESTED in seen
    assert seen.count(AuditEventType.WORKFLOW_STARTED) == 1
    assert res.status is WorkflowStatus.AWAITING_REVIEW


def test_exhausted_retries_mark_the_workflow_stalled(tmp_path: Path) -> None:
    from procurement_worker.errors import WorkflowStalledError
    from procurement_worker.repository import FlakyPORepository, JsonFilePORepository
    from tests.conftest import ROOT
    from tests.support import copy_pos

    flaky = FlakyPORepository(JsonFilePORepository(copy_pos(tmp_path), source_root=ROOT), 99)
    svc = make_service(tmp_path, po_repo=flaky)
    with pytest.raises(WorkflowStalledError):
        svc.start("intake-stall", invoice_payload(1040))
    wid = workflow_id_for("intake-stall")
    view = svc.get(wid)
    assert view.status is WorkflowStatus.STALLED
    assert view.last_error and "TransientRepositoryError" in view.last_error
    seen = types(svc, wid)
    assert seen.count(AuditEventType.NODE_FAILED) == 3  # NODE_RETRY_POLICY: 3 attempts
    assert AuditEventType.WORKFLOW_STALLED in seen
