"""T5.3: review SLA sweep — escalate, never decide (PRD §10, D-18)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from procurement_worker.audit import AuditEventType
from procurement_worker.models import WorkflowStatus
from tests.support import FIXED_NOW, invoice_payload, make_service


def setup(tmp_path: Path) -> tuple[Any, dict[str, Any], str, str]:
    now = {"t": FIXED_NOW}
    svc = make_service(tmp_path, clock=lambda: now["t"])
    old = svc.start("intake-old", invoice_payload(1024)).workflow_id
    now["t"] = FIXED_NOW + timedelta(hours=72)
    recent = svc.start("intake-recent", invoice_payload(1026)).workflow_id
    now["t"] = FIXED_NOW + timedelta(hours=73)
    return svc, now, old, recent


def escalations(svc: Any, wid: str) -> int:
    return sum(e.event_type is AuditEventType.REVIEW_OVERDUE_ESCALATED for e in svc.events(wid))


def test_overdue_review_is_escalated_exactly_once(tmp_path: Path) -> None:
    svc, _, old, recent = setup(tmp_path)
    invokes: list[Any] = []
    real = svc._invoke
    svc._invoke = lambda *a, **k: invokes.append(a) or real(*a, **k)

    assert svc.sweep_overdue() == [old]
    assert svc.sweep_overdue() == []
    assert escalations(svc, old) == 1 and escalations(svc, recent) == 0
    assert invokes == []  # no graph resumes
    assert svc.conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0
    view = svc.get(old)
    assert view.escalated and view.status is WorkflowStatus.AWAITING_REVIEW
    assert view.pending is not None  # still paused for a human
    assert not svc.get(recent).escalated


def test_escalated_case_still_accepts_a_normal_decision(tmp_path: Path) -> None:
    svc, _, old, _ = setup(tmp_path)
    svc.sweep_overdue()
    cycle = svc.get(old).pending["review_cycle"]
    view = svc.submit_decision(
        old,
        {
            "reviewer_id": "dev.reviewer",
            "decision": "REJECT",
            "reason": "Over-delivery was not authorised.",
            "review_cycle": cycle,
        },
    )
    assert view.status is WorkflowStatus.REJECTED


def test_a_new_review_cycle_resets_the_escalation(tmp_path: Path) -> None:
    svc, now, old, _ = setup(tmp_path)
    svc.sweep_overdue()
    cycle = svc.get(old).pending["review_cycle"]
    svc.submit_decision(
        old,
        {
            "reviewer_id": "dev.reviewer",
            "decision": "REQUEST_INFORMATION",
            "reason": "Please confirm the delivery.",
            "review_cycle": cycle,
        },
    )
    assert not svc.get(old).escalated  # AWAITING_INFORMATION starts a new wait
    svc.provide_information(old, "dev.reviewer", "Delivery confirmed by the warehouse.")
    assert svc.get(old).status is WorkflowStatus.AWAITING_REVIEW and not svc.get(old).escalated
    now["t"] += timedelta(hours=73)
    assert old in svc.sweep_overdue()  # the other case is now overdue too
    assert escalations(svc, old) == 2  # one per wait, keyed by awaiting_since


def test_sweep_by_operator_is_attributed(tmp_path: Path) -> None:
    svc, _, old, _ = setup(tmp_path)
    svc.sweep_overdue(operator_id="dev.operator")
    event = next(
        e for e in svc.events(old) if e.event_type is AuditEventType.REVIEW_OVERDUE_ESCALATED
    )
    assert event.actor == "operator:dev.operator"
    assert [
        r.workflow_id for r in svc.list_workflows(WorkflowStatus.AWAITING_REVIEW, escalated=True)
    ] == [old]
