"""T3.5: interrupt-based review, information requests, corrections (SQLite checkpointer)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from procurement_worker.audit import AuditEventType
from procurement_worker.config import RulesConfig
from procurement_worker.errors import DecisionRejectedError, WorkflowStateError
from procurement_worker.models import ApprovalChoice, ReconciliationStatus, WorkflowStatus
from tests.support import invoice_payload, make_service

REASON = "Supplier confirmed the details by phone."


def start(svc: Any, name: int, intake: str | None = None) -> str:
    return str(svc.start(intake or f"intake-{name}", invoice_payload(name)).workflow_id)


def body(
    svc: Any, wid: str, decision: str, reviewer: str = "dev.reviewer", **extra: Any
) -> dict[str, Any]:
    cycle = svc.get(wid).pending["review_cycle"]
    return {
        "reviewer_id": reviewer,
        "decision": decision,
        "reason": REASON,
        "review_cycle": cycle,
        **extra,
    }


def types(svc: Any, wid: str) -> list[AuditEventType]:
    return [e.event_type for e in svc.events(wid)]


def checkpoint_id(svc: Any, wid: str) -> str:
    return str(svc.graph.get_state(svc.config(wid)).config["configurable"]["checkpoint_id"])


def test_discrepancy_pauses_with_pending_packet(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1024)
    view = svc.get(wid)
    assert view.status is WorkflowStatus.AWAITING_REVIEW
    assert view.next_nodes == ("human_review",)
    assert view.pending is not None
    assert view.pending["type"] == "REVIEW_REQUIRED"
    assert view.pending["review_cycle"] == 1
    assert view.pending["workflow_id"] == wid


def test_reject_completes_as_rejected(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1024)
    view = svc.submit_decision(wid, body(svc, wid, "REJECT"))
    assert view.status is WorkflowStatus.REJECTED
    assert view.pending is None
    assert len(svc.decisions.list_for_workflow(wid)) == 1
    seen = types(svc, wid)
    for t in (
        AuditEventType.DECISION_SUBMITTED,
        AuditEventType.DECISION_APPLIED,
        AuditEventType.CASE_OUTCOME,
        AuditEventType.WORKFLOW_COMPLETED,
    ):
        assert seen.count(t) == 1, t
    applied = next(e for e in svc.events(wid) if e.event_type is AuditEventType.DECISION_APPLIED)
    assert applied.actor == "human:dev.reviewer"
    state = svc.graph.get_state(svc.config(wid)).values
    assert state["workflow_status"] is WorkflowStatus.REJECTED


def test_refused_decision_never_touches_the_graph(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1026)
    before = checkpoint_id(svc, wid)
    with pytest.raises(DecisionRejectedError) as info:
        svc.submit_decision(wid, body(svc, wid, "APPROVE"))
    assert info.value.code == "NOT_ALLOWED"
    assert svc.get(wid).status is WorkflowStatus.AWAITING_REVIEW
    assert checkpoint_id(svc, wid) == before
    assert AuditEventType.DECISION_REFUSED in types(svc, wid)
    assert svc.decisions.list_for_workflow(wid) == []
    # still decidable afterwards
    assert svc.submit_decision(wid, body(svc, wid, "REJECT")).status is WorkflowStatus.REJECTED


def test_decisions_outside_review_are_refused(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1040)  # RECONCILED
    with pytest.raises(WorkflowStateError, match="NOT_AWAITING"):
        svc.submit_decision(
            wid,
            {
                "reviewer_id": "dev.reviewer",
                "decision": "REJECT",
                "reason": REASON,
                "review_cycle": 1,
            },
        )
    with pytest.raises(WorkflowStateError, match="NOT_AWAITING"):
        svc.provide_information(wid, "dev.reviewer", "some note here")


def test_request_information_then_provide_re_evaluates(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1027)
    view = svc.submit_decision(wid, body(svc, wid, "REQUEST_INFORMATION"))
    assert view.status is WorkflowStatus.AWAITING_INFORMATION
    assert view.pending is not None and view.pending["type"] == "AWAITING_INFORMATION"
    assert view.pending["requested"] == REASON
    with pytest.raises(DecisionRejectedError) as info:
        svc.provide_information(wid, "dev.operator", "The PO is being created.")
    assert info.value.code == "IMPERSONATION"
    view = svc.provide_information(wid, "dev.reviewer", "The PO is being created.")
    assert view.status is WorkflowStatus.AWAITING_REVIEW
    assert view.review_cycles == 2
    assert view.pending is not None and view.pending["review_cycle"] == 2
    assert view.reconciliation_result is not None
    assert view.reconciliation_result.status is ReconciliationStatus.PO_NOT_FOUND
    seen = types(svc, wid)
    assert seen.count(AuditEventType.INFORMATION_REQUESTED) == 1
    assert seen.count(AuditEventType.INFORMATION_PROVIDED) == 1
    state = svc.graph.get_state(svc.config(wid)).values
    assert [i.actor_id for i in state["information"]] == ["dev.reviewer"]


def test_correct_po_id_reconciles_and_keeps_original_intake(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1038)
    assert svc.get(wid).reconciliation_result.status is ReconciliationStatus.INCOMPLETE_DATA
    corr = [{"field": "po_id", "new_value": "PO-501"}]
    with pytest.raises(DecisionRejectedError) as info:
        svc.submit_decision(wid, body(svc, wid, "CORRECT_DATA", corrections=corr))
    assert info.value.code == "NO_PERMISSION"
    view = svc.submit_decision(
        wid, body(svc, wid, "CORRECT_DATA", reviewer="dev.supervisor", corrections=corr)
    )
    assert view.status is WorkflowStatus.RECONCILED
    assert view.invoice_version == 2
    stored = svc.conn.execute("SELECT raw_payload FROM intakes").fetchone()[0]
    assert "po_id" not in json.loads(stored)
    corrected = next(e for e in svc.events(wid) if e.event_type is AuditEventType.INVOICE_CORRECTED)
    assert corrected.payload["changes"] == [{"field": "po_id", "before": None, "after": "PO-501"}]
    assert corrected.payload["invoice_version"] == 2


def test_correct_item_id_reconciles(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1029)
    corr = [{"field": "line_items[INV-L1].item_id", "new_value": "ITEM-100"}]
    view = svc.submit_decision(
        wid, body(svc, wid, "CORRECT_DATA", reviewer="dev.supervisor", corrections=corr)
    )
    assert view.status is WorkflowStatus.RECONCILED
    assert view.reconciliation_result.status is ReconciliationStatus.MATCHED


def test_concurrent_decisions_only_one_wins(tmp_path: Path) -> None:
    first = make_service(tmp_path)
    wid = start(first, 1024)
    second = make_service(tmp_path)
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def submit(svc: Any) -> None:
        payload = body(svc, wid, "REJECT")
        barrier.wait()
        try:
            svc.submit_decision(wid, payload)
            outcomes.append("ok")
        except WorkflowStateError:
            outcomes.append("refused")

    threads = [threading.Thread(target=submit, args=(s,)) for s in (first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["ok", "refused"]
    assert len(first.decisions.list_for_workflow(wid)) == 1
    assert first.get(wid).status is WorkflowStatus.REJECTED


def test_review_cycle_limit_fails_the_workflow(tmp_path: Path, rules: RulesConfig) -> None:
    limited = rules.model_copy(
        update={"review": rules.review.model_copy(update={"max_review_cycles": 3})}
    )
    svc = make_service(tmp_path, rules=limited)
    wid = start(svc, 1027)
    for cycle in (1, 2):
        view = svc.submit_decision(wid, body(svc, wid, "REQUEST_INFORMATION"))
        assert view.status is WorkflowStatus.AWAITING_INFORMATION
        view = svc.provide_information(wid, "dev.reviewer", f"Still checking (cycle {cycle}).")
        assert view.review_cycles == cycle + 1
    view = svc.submit_decision(wid, body(svc, wid, "REQUEST_INFORMATION"))
    assert view.status is WorkflowStatus.FAILED
    failed = next(e for e in svc.events(wid) if e.event_type is AuditEventType.WORKFLOW_FAILED)
    assert failed.payload["error_code"] == "MAX_REVIEW_CYCLES"


def test_decisions_are_only_appended_by_the_service(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1024)
    in_graph = False
    calls: list[bool] = []
    real_append = svc.decisions.append
    real_invoke = svc.graph.invoke

    def spy_append(decision: Any) -> None:
        calls.append(in_graph)
        real_append(decision)

    def spy_invoke(*args: Any, **kwargs: Any) -> Any:
        nonlocal in_graph
        in_graph = True
        try:
            return real_invoke(*args, **kwargs)
        finally:
            in_graph = False

    svc.decisions.append = spy_append
    svc.graph.invoke = spy_invoke
    svc.submit_decision(wid, body(svc, wid, "REJECT"))
    assert calls == [False]


def test_forged_resume_is_refused_inside_the_graph(tmp_path: Path) -> None:
    """A resume that bypasses the service is re-validated by the node and re-paused."""
    from langgraph.types import Command

    svc = make_service(tmp_path)
    wid = start(svc, 1024)
    forged = {
        "decision_id": "forged",
        "workflow_id": wid,
        "review_cycle": 1,
        "reviewer_id": "dev.reviewer",
        "decision": ApprovalChoice.REJECT.value,
        "reason": REASON,
        "corrections": [],
        "created_at": "2026-12-19T10:00:00Z",
    }
    svc.graph.invoke(Command(resume=forged), svc.config(wid), context=svc.ctx, durability="sync")
    pending = svc.get(wid).pending
    assert pending is not None and pending["error"]["code"] == "UNRECORDED"
    refused = [e for e in svc.events(wid) if e.event_type is AuditEventType.DECISION_REFUSED]
    assert len(refused) == 1 and refused[0].payload["where"] == "graph"
    # A real decision still goes through on the re-paused interrupt.
    assert svc.submit_decision(wid, body(svc, wid, "REJECT")).status is WorkflowStatus.REJECTED
    assert len([e for e in svc.events(wid) if e.event_type is AuditEventType.DECISION_REFUSED]) == 1
