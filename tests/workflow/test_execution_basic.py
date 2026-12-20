"""T3.6: guarded idempotent execution (AC-10), restart-safe resume (AC-13)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from procurement_worker import nodes
from procurement_worker.audit import AuditEventType
from procurement_worker.execution import idempotency_key_for
from procurement_worker.models import (
    ActionStatus,
    ApprovalChoice,
    ApprovalDecision,
    ApprovalStatus,
    WorkflowStatus,
)
from tests.support import FIXED_NOW, invoice_payload, make_service, runtime_for

REASON = "Warehouse confirmed the extra units."


def start(svc: Any, name: int) -> str:
    return str(svc.start(f"intake-{name}", invoice_payload(name)).workflow_id)


def approve(svc: Any, wid: str, reviewer: str = "dev.reviewer") -> Any:
    cycle = svc.get(wid).pending["review_cycle"]
    return svc.submit_decision(
        wid,
        {"reviewer_id": reviewer, "decision": "APPROVE", "reason": REASON, "review_cycle": cycle},
    )


def rows(svc: Any, table: str) -> int:
    return int(svc.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def types(svc: Any, wid: str) -> list[AuditEventType]:
    return [e.event_type for e in svc.events(wid)]


def state_of(svc: Any, wid: str) -> dict[str, Any]:
    return dict(svc.graph.get_state(svc.config(wid)).values)


def forged_approve(wid: str, reviewer: str = "dev.reviewer", cycle: int = 1) -> ApprovalDecision:
    return ApprovalDecision(
        decision_id=str(uuid.uuid4()),
        workflow_id=wid,
        review_cycle=cycle,
        reviewer_id=reviewer,
        decision=ApprovalChoice.APPROVE,
        reason=REASON,
        corrections=[],
        created_at=FIXED_NOW,
    )


# ---- normal path and duplicate ---------------------------------------------------------


def test_approved_discrepancy_is_accepted_once(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1024)
    view = approve(svc, wid)
    assert view.status is WorkflowStatus.ACCEPTED
    assert view.execution_result is not None
    assert view.execution_result.outcome == "EXECUTED"
    assert view.execution_result.external_ref.startswith("AP-")
    assert rows(svc, "actions") == 1 and rows(svc, "simulated_ap_ledger") == 1
    action = svc.actions.get_by_key(view.execution_result.idempotency_key)
    assert action.status is ActionStatus.SUCCEEDED and action.attempts == 1
    seen = types(svc, wid)
    assert seen.count(AuditEventType.ACTION_REQUESTED) == 1
    assert seen.count(AuditEventType.ACTION_SUCCEEDED) == 1
    outcome = next(e for e in svc.events(wid) if e.event_type is AuditEventType.CASE_OUTCOME)
    assert outcome.payload["execution"]["outcome"] == "EXECUTED"

    # the executor runs again with the same approved state → no second AP call
    again = svc.executor.execute(state_of(svc, wid), svc.ctx)
    assert again.outcome == "DUPLICATE_PREVENTED"
    assert again.external_ref == view.execution_result.external_ref
    assert rows(svc, "simulated_ap_ledger") == 1
    assert svc.ap.calls == 1
    assert AuditEventType.DUPLICATE_EXECUTION_PREVENTED in types(svc, wid)


def test_idempotency_key_is_the_business_identity(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1024)
    invoice = state_of(svc, wid)["invoice"]
    key = idempotency_key_for(invoice)
    assert key.startswith("akey_") and len(key) == 37
    assert key == idempotency_key_for(invoice.model_copy())
    assert key != idempotency_key_for(invoice.model_copy(update={"invoice_id": "INV-OTHER"}))


# ---- AC-10: forged states, node called directly -----------------------------------------


def _forged_cases(svc: Any) -> list[tuple[str, dict[str, Any]]]:
    wid = start(svc, 1024)
    base = state_of(svc, wid)
    blocked_wid = start(svc, 1026)
    blocked = state_of(svc, blocked_wid)
    reject = forged_approve(wid).model_copy(update={"decision": ApprovalChoice.REJECT})
    return [
        ("no decision", {**base, "decision": None, "approval_status": ApprovalStatus.APPROVED}),
        (
            "REJECT decision",
            {**base, "decision": reject, "approval_status": ApprovalStatus.APPROVED},
        ),
        (
            "unregistered reviewer",
            {
                **base,
                "decision": forged_approve(wid, reviewer="mallory"),
                "approval_status": ApprovalStatus.APPROVED,
            },
        ),
        (
            "APPROVE on BLOCKED",
            {
                **blocked,
                "decision": forged_approve(blocked_wid),
                "approval_status": ApprovalStatus.APPROVED,
            },
        ),
        (
            "APPROVE not in decisions table",
            {**base, "decision": forged_approve(wid), "approval_status": ApprovalStatus.APPROVED},
        ),
        (
            "decision of another workflow",
            {
                **base,
                "decision": forged_approve(blocked_wid),
                "approval_status": ApprovalStatus.APPROVED,
            },
        ),
    ]


def test_ac10_forged_states_never_execute(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    for label, state in _forged_cases(svc):
        update = nodes.execute_approved_action(state, runtime_for(svc.ctx))  # type: ignore[arg-type]
        result = update["execution_result"]
        assert result.outcome == "GUARD_VIOLATION", label
        assert update["error"].code == "APPROVAL_GUARD_VIOLATION", label
    assert rows(svc, "actions") == 0
    assert rows(svc, "simulated_ap_ledger") == 0


def test_ac10_recorded_decision_with_tampered_fields_is_refused(tmp_path: Path) -> None:
    """Check 3 compares the whole decision, not only its id."""
    svc = make_service(tmp_path)
    wid = start(svc, 1024)
    cycle = svc.get(wid).pending["review_cycle"]
    svc.submit_decision(
        wid,
        {
            "reviewer_id": "dev.reviewer",
            "decision": "REJECT",
            "reason": REASON,
            "review_cycle": cycle,
        },
    )
    real = svc.decisions.list_for_workflow(wid)[0]
    state = {
        **state_of(svc, wid),
        "decision": real.model_copy(update={"decision": ApprovalChoice.APPROVE}),
        "approval_status": ApprovalStatus.APPROVED,
    }
    update = nodes.execute_approved_action(state, runtime_for(svc.ctx))  # type: ignore[arg-type]
    assert update["execution_result"].outcome == "GUARD_VIOLATION"
    assert rows(svc, "simulated_ap_ledger") == 0


def test_ac10_forged_update_state_via_langgraph_fails(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = start(svc, 1024)
    config = svc.config(wid)
    svc.graph.update_state(
        config,
        {"decision": forged_approve(wid), "approval_status": ApprovalStatus.APPROVED},
        as_node="human_review",
    )
    svc.graph.invoke(None, config, context=svc.ctx, durability="sync")
    view = svc.get(wid)
    assert view.status is WorkflowStatus.FAILED
    assert view.execution_result is not None and view.execution_result.outcome == "GUARD_VIOLATION"
    failed = next(e for e in svc.events(wid) if e.event_type is AuditEventType.WORKFLOW_FAILED)
    assert failed.payload["error_code"] == "APPROVAL_GUARD_VIOLATION"
    assert rows(svc, "actions") == 0
    assert rows(svc, "simulated_ap_ledger") == 0


def test_inactive_reviewer_cannot_execute_after_approval(tmp_path: Path, reviewers: Any) -> None:
    """Check 4 re-runs the policy at execution time (the reviewer was deactivated)."""
    svc = make_service(tmp_path)
    wid = start(svc, 1024)
    cycle = svc.get(wid).pending["review_cycle"]
    from procurement_worker.approval import validate_decision

    recorded = validate_decision(
        {
            "reviewer_id": "dev.reviewer",
            "decision": "APPROVE",
            "reason": REASON,
            "review_cycle": cycle,
        },
        packet=svc.get(wid).pending,
        registry=svc.reviewers,
        rules=svc.rules,
        workflow_id=wid,
        now=FIXED_NOW,
    )
    svc.decisions.append(recorded)
    deactivated = reviewers.model_copy(
        update={
            "reviewers": tuple(
                r.model_copy(update={"active": False}) if r.id == "dev.reviewer" else r
                for r in reviewers.reviewers
            )
        }
    )
    ctx = svc.ctx.__class__(**{**svc.ctx.__dict__, "reviewers": deactivated})
    state = {**state_of(svc, wid), "decision": recorded, "approval_status": ApprovalStatus.APPROVED}
    update = nodes.execute_approved_action(state, runtime_for(ctx))  # type: ignore[arg-type]
    assert update["execution_result"].outcome == "GUARD_VIOLATION"
    assert "not an active registered reviewer" in update["execution_result"].error


# ---- AC-13: restart-safe resume ----------------------------------------------------------


def test_ac13_resume_on_a_new_service_instance(tmp_path: Path) -> None:
    first = make_service(tmp_path)
    wid = start(first, 1024)
    assert first.get(wid).status is WorkflowStatus.AWAITING_REVIEW
    first.close()
    del first

    second = make_service(tmp_path)
    view = approve(second, wid)
    assert view.status is WorkflowStatus.ACCEPTED
    started = [
        e.payload["node"] for e in second.events(wid) if e.event_type is AuditEventType.NODE_STARTED
    ]
    assert started.count("reconcile_records") == 1
    assert started.count("investigate_discrepancy") == 1
    assert started.count("intake_invoice") == 1
    assert rows(second, "simulated_ap_ledger") == 1


@pytest.mark.parametrize("name", [1040])
def test_matched_cases_never_create_actions(tmp_path: Path, name: int) -> None:
    svc = make_service(tmp_path)
    start(svc, name)
    assert rows(svc, "actions") == 0
