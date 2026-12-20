"""T5.1: every row of the §31.8 expected-outcomes table, plus routing and operator checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from procurement_worker.audit import AuditEventType
from procurement_worker.errors import DecisionRejectedError, WorkflowStalledError
from procurement_worker.execution import FaultMode
from procurement_worker.models import ActionStatus, ApprovalStatus, WorkflowStatus
from tests.support import invoice_payload, make_service

REASON = "Warehouse confirmed the extra units."


def paused_1024(tmp_path: Path) -> tuple[Any, str]:
    svc = make_service(tmp_path)
    wid = svc.start("intake-1024", invoice_payload(1024)).workflow_id
    assert svc.get(wid).status is WorkflowStatus.AWAITING_REVIEW
    return svc, wid


def approve(svc: Any, wid: str) -> Any:
    cycle = svc.get(wid).pending["review_cycle"]
    return svc.submit_decision(
        wid,
        {
            "reviewer_id": "dev.reviewer",
            "decision": "APPROVE",
            "reason": REASON,
            "review_cycle": cycle,
        },
    )


def ledger(svc: Any) -> int:
    return int(svc.conn.execute("SELECT COUNT(*) FROM simulated_ap_ledger").fetchone()[0])


def action_of(svc: Any) -> Any:
    rows = svc.conn.execute("SELECT idempotency_key FROM actions").fetchall()
    assert len(rows) == 1
    return svc.actions.get_by_key(rows[0][0])


def types(svc: Any, wid: str) -> list[AuditEventType]:
    return [e.event_type for e in svc.events(wid)]


# ---- §31.8 rows ----------------------------------------------------------------------------


def test_row1_normal_approval(tmp_path: Path) -> None:
    svc, wid = paused_1024(tmp_path)
    assert approve(svc, wid).status is WorkflowStatus.ACCEPTED
    assert svc.ap.calls == 1 and ledger(svc) == 1
    assert action_of(svc).status is ActionStatus.SUCCEEDED


def test_row2_execute_again_after_success(tmp_path: Path) -> None:
    svc, wid = paused_1024(tmp_path)
    approve(svc, wid)
    state = dict(svc.graph.get_state(svc.config(wid)).values)
    assert svc.executor.execute(state, svc.ctx).outcome == "DUPLICATE_PREVENTED"
    assert svc.ap.calls == 1 and ledger(svc) == 1
    assert action_of(svc).status is ActionStatus.SUCCEEDED


def test_row3_timeout_after_commit(tmp_path: Path) -> None:
    svc, wid = paused_1024(tmp_path)
    svc.ap.set_fault(FaultMode.TIMEOUT_AFTER_COMMIT, first_calls=1)
    view = approve(svc, wid)
    assert view.status is WorkflowStatus.ACTION_UNKNOWN
    assert view.pending["type"] == "ACTION_OUTCOME_UNKNOWN"
    assert view.execution_result.outcome == "UNKNOWN"
    assert svc.ap.calls == 1  # no blind retry
    assert action_of(svc).status is ActionStatus.UNKNOWN

    [resolution] = svc.resolve_unknown_actions("dev.operator")
    assert resolution.finding == "EXECUTED"
    assert resolution.workflow_status is WorkflowStatus.ACCEPTED
    assert svc.ap.calls == 1 and ledger(svc) == 1
    assert action_of(svc).status is ActionStatus.SUCCEEDED
    reconciled = next(
        e for e in svc.events(wid) if e.event_type is AuditEventType.ACTION_RECONCILED
    )
    assert reconciled.actor == "operator:dev.operator"
    assert svc.get(wid).execution_result.external_ref == action_of(svc).external_ref


def test_row4_timeout_before_commit_first_call_only(tmp_path: Path) -> None:
    svc, wid = paused_1024(tmp_path)
    svc.ap.set_fault(FaultMode.TIMEOUT_BEFORE_COMMIT, first_calls=1)
    assert approve(svc, wid).status is WorkflowStatus.ACTION_UNKNOWN
    assert ledger(svc) == 0

    [resolution] = svc.resolve_unknown_actions("dev.operator")
    assert resolution.finding == "NOT_EXECUTED"
    assert resolution.workflow_status is WorkflowStatus.ACCEPTED
    assert svc.ap.calls == 2 and ledger(svc) == 1
    action = action_of(svc)
    assert action.status is ActionStatus.SUCCEEDED and action.attempts == 2


def test_row5_ap_rejects(tmp_path: Path) -> None:
    svc, wid = paused_1024(tmp_path)
    svc.ap.set_fault(FaultMode.FAIL_BEFORE_COMMIT)
    view = approve(svc, wid)
    assert view.status is WorkflowStatus.FAILED
    assert svc.ap.calls == 1 and ledger(svc) == 0
    assert action_of(svc).status is ActionStatus.FAILED
    failed = next(e for e in svc.events(wid) if e.event_type is AuditEventType.WORKFLOW_FAILED)
    assert failed.payload["error_code"] == "ACTION_FAILED"


def test_row6_crash_after_claim_before_the_ap_call(tmp_path: Path) -> None:
    svc, wid = paused_1024(tmp_path)
    real_claim = svc.actions.claim

    def crash(*args: Any, **kwargs: Any) -> Any:
        real_claim(*args, **kwargs)
        raise RuntimeError("process crashed after claiming")

    svc.actions.claim = crash
    with pytest.raises(WorkflowStalledError):
        approve(svc, wid)
    assert svc.get(wid).status is WorkflowStatus.STALLED
    assert action_of(svc).status is ActionStatus.PENDING
    assert svc.ap.calls == 0

    svc.actions.claim = real_claim
    svc.recover(wid, "dev.operator")
    assert svc.get(wid).status is WorkflowStatus.ACTION_UNKNOWN
    assert action_of(svc).status is ActionStatus.UNKNOWN
    assert svc.ap.calls == 0  # never called blindly

    [resolution] = svc.resolve_unknown_actions("dev.operator")
    assert resolution.finding == "NOT_EXECUTED"
    assert svc.get(wid).status is WorkflowStatus.ACCEPTED
    assert svc.ap.calls == 1 and ledger(svc) == 1


def test_row7_po_amended_after_review(tmp_path: Path) -> None:
    svc, wid = paused_1024(tmp_path)
    path = tmp_path / "purchase_orders" / "po_501.json"
    po = json.loads(path.read_text())
    po["version"] = 2
    po["line_items"][0]["quantity_ordered"] = "100"
    path.write_text(json.dumps(po))
    svc.po_repo.reload()

    view = approve(svc, wid)
    assert view.status is WorkflowStatus.RECONCILED
    assert view.reconciliation_result.po_version == 2
    assert svc.ap.calls == 0 and ledger(svc) == 0
    assert svc.conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 0
    voided = next(e for e in svc.events(wid) if e.event_type is AuditEventType.APPROVAL_VOIDED)
    assert (voided.payload["old_version"], voided.payload["new_version"]) == (1, 2)
    state = svc.graph.get_state(svc.config(wid)).values
    assert state["approval_status"] is ApprovalStatus.VOIDED


def test_row7b_po_amended_but_still_different_needs_a_new_review(tmp_path: Path) -> None:
    svc, wid = paused_1024(tmp_path)
    path = tmp_path / "purchase_orders" / "po_501.json"
    po = json.loads(path.read_text())
    po["version"] = 2
    po["line_items"][0]["quantity_ordered"] = "95"
    path.write_text(json.dumps(po))
    svc.po_repo.reload()
    view = approve(svc, wid)
    assert view.status is WorkflowStatus.AWAITING_REVIEW
    assert view.review_cycles == 2 and view.pending["case"]["po_version"] == 2
    assert ledger(svc) == 0
    # the new cycle can be approved normally
    assert approve(svc, wid).status is WorkflowStatus.ACCEPTED
    assert ledger(svc) == 1


# Row 8 (forged approval in state) is covered by tests/workflow/test_execution_basic.py (AC-10).


# ---- attempts exhausted, operator checks, routing -------------------------------------------


def test_attempts_exhausted_fail_the_workflow(tmp_path: Path, rules: Any) -> None:
    limited = rules.model_copy(
        update={"execution": rules.execution.model_copy(update={"max_action_attempts": 1})}
    )
    svc = make_service(tmp_path, rules=limited)
    wid = svc.start("intake-1024", invoice_payload(1024)).workflow_id
    svc.ap.set_fault(FaultMode.TIMEOUT_BEFORE_COMMIT)
    approve(svc, wid)
    [resolution] = svc.resolve_unknown_actions("dev.operator")
    assert resolution.workflow_status is WorkflowStatus.FAILED
    assert svc.ap.calls == 1 and ledger(svc) == 0


def test_only_operators_may_reconcile(tmp_path: Path) -> None:
    svc, _ = paused_1024(tmp_path)
    for who in ("dev.reviewer", "system:digital-worker", "nobody"):
        with pytest.raises(DecisionRejectedError) as info:
            svc.resolve_unknown_actions(who)
        assert info.value.code == "NOT_OPERATOR"
    assert svc.resolve_unknown_actions("dev.operator") == []


def test_resume_value_is_only_a_nudge(tmp_path: Path) -> None:
    """Resuming without resolving keeps the case paused: the actions table decides."""
    from langgraph.types import Command

    svc, wid = paused_1024(tmp_path)
    svc.ap.set_fault(FaultMode.TIMEOUT_AFTER_COMMIT, first_calls=1)
    approve(svc, wid)
    svc.graph.invoke(
        Command(resume={"reconciled_by": "operator:fake"}),
        svc.config(wid),
        context=svc.ctx,
        durability="sync",
    )
    view = svc.get(wid)
    assert view.pending["type"] == "ACTION_OUTCOME_UNKNOWN"
    assert action_of(svc).status is ActionStatus.UNKNOWN
    assert svc.ap.calls == 1
