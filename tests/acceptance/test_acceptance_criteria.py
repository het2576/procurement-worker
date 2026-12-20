"""PRD §15.1 acceptance criteria AC-01 … AC-14 (test names from §36.1).

Each test stands alone on a fresh ``tmp_path``: its own SQLite files and its own copy of the PO
fixtures. The LLM is always a fake; no test touches the network.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from langgraph.types import Command

from procurement_worker import money
from procurement_worker.approval import render_review_packet_text
from procurement_worker.audit import AuditEventType
from procurement_worker.config import load_rules
from procurement_worker.errors import (
    DecisionRejectedError,
    IntakeConflictError,
    WorkflowStalledError,
)
from procurement_worker.execution import FaultMode
from procurement_worker.ingestion import load_json_text
from procurement_worker.investigation import Investigator
from procurement_worker.llm import FakeLLMClient, FakeScripts, Permanent, Timeout, Transient
from procurement_worker.models import (
    ApprovalChoice,
    ApprovalDecision,
    ApprovalStatus,
    InvestigationStatus,
    ReconciliationStatus,
    WorkflowStatus,
)
from procurement_worker.repository import FlakyPORepository, JsonFilePORepository
from tests.conftest import ROOT, RULES_PATH
from tests.support import FIXED_NOW, copy_pos, fixed_clock, invoice_payload, make_service
from tests.support import test_settings as settings_for

REASON = "Checked with the requester and the warehouse; difference explained."


# ---- helpers (local, so the suite reads on its own) ---------------------------------------------


def service(tmp_path: Path, **kwargs: Any) -> Any:
    tmp_path.mkdir(parents=True, exist_ok=True)
    return make_service(tmp_path, **kwargs)


def llm_service(tmp_path: Path, script: list[Any] | None = None, **settings: Any) -> Any:
    """A service whose investigation runs on a scripted fake (template output by default)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg = settings_for(
        investigation_enabled=True,
        worker_db_path=tmp_path / "worker.sqlite3",
        checkpoint_db_path=tmp_path / "checkpoints.sqlite3",
        **settings,
    )
    rules = load_rules(RULES_PATH)
    kwargs: dict[str, Any] = {"settings": cfg, "rules": rules}
    if script is not None:
        kwargs["investigator"] = Investigator(
            FakeLLMClient(script), cfg, rules, fixed_clock, sleep=lambda _s: None
        )
    return make_service(tmp_path, **kwargs)


def start(svc: Any, name: int, intake_id: str | None = None) -> str:
    return str(svc.start(intake_id or f"intake-{name}", invoice_payload(name)).workflow_id)


def decide(svc: Any, wid: str, decision: str, reviewer: str = "dev.reviewer") -> Any:
    cycle = svc.get(wid).pending["review_cycle"]
    return svc.submit_decision(
        wid,
        {"reviewer_id": reviewer, "decision": decision, "reason": REASON, "review_cycle": cycle},
    )


def state_of(svc: Any, wid: str) -> dict[str, Any]:
    return dict(svc.graph.get_state(svc.config(wid)).values)


def visited(svc: Any, wid: str) -> list[str]:
    return [
        str(e.payload["node"])
        for e in svc.events(wid)
        if e.event_type is AuditEventType.NODE_STARTED
    ]


def rows(svc: Any, table: str) -> int:
    return int(svc.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def only_discrepancy(svc: Any, wid: str) -> Any:
    result = svc.get(wid).reconciliation_result
    assert result is not None
    [d] = result.discrepancies
    return d


# ---- AC-01 … AC-14 -------------------------------------------------------------------------------


def test_ac01_exact_match_is_matched(tmp_path: Path) -> None:
    """AC-01: A valid invoice and matching PO produce a `MATCHED` result."""
    svc = service(tmp_path)
    for name in (1001, 1040):  # with and without tax
        wid = start(svc, name)
        view = svc.get(wid)
        assert view.reconciliation_result is not None
        assert view.reconciliation_result.status is ReconciliationStatus.MATCHED, name
        assert view.reconciliation_result.discrepancies == []
        assert view.status is WorkflowStatus.RECONCILED
        assert "human_review" not in visited(svc, wid)
    assert rows(svc, "simulated_ap_ledger") == 0


def test_ac02_quantity_mismatch_values(tmp_path: Path) -> None:
    """AC-02: A quantity mismatch is detected with the correct values and difference."""
    svc = service(tmp_path)
    over = only_discrepancy(svc, start(svc, 1024))
    assert (over.check_id, over.scope, over.code) == ("QUANTITY", "INV-L1", "QUANTITY_OVER")
    assert (over.invoice_value, over.reference_value) == ("100", "90")
    assert over.difference == Decimal("10")
    assert over.amount_impact == Decimal("5000.00")
    assert over.severity == "HIGH"
    assert over.field == "line_items[INV-L1].quantity"

    under = only_discrepancy(svc, start(svc, 1036))
    assert under.code == "QUANTITY_UNDER"
    assert under.difference == Decimal("-10")
    assert under.amount_impact == Decimal("-5000.00")
    assert under.severity == "MEDIUM"


def test_ac03_unit_price_mismatch(tmp_path: Path) -> None:
    """AC-03: A unit-price mismatch is detected."""
    svc = service(tmp_path)
    wid = start(svc, 1025)
    d = only_discrepancy(svc, wid)
    assert (d.check_id, d.scope, d.code) == ("UNIT_PRICE", "INV-L1", "PRICE_HIGHER")
    assert d.difference == Decimal("20.00")
    assert d.amount_impact == Decimal("1800.00")
    assert svc.get(wid).status is WorkflowStatus.AWAITING_REVIEW


def test_ac04_supplier_mismatch_blocked_and_reviewed(tmp_path: Path) -> None:
    """AC-04: A supplier mismatch is blocked and routed to review."""
    svc = service(tmp_path)
    wid = start(svc, 1026)
    view = svc.get(wid)
    assert view.reconciliation_result is not None
    assert view.reconciliation_result.status is ReconciliationStatus.BLOCKED
    assert only_discrepancy(svc, wid).code == "SUPPLIER_MISMATCH"
    assert view.status is WorkflowStatus.AWAITING_REVIEW
    assert "human_review" in visited(svc, wid)
    assert view.pending is not None and "APPROVE" not in view.pending["allowed_decisions"]
    for reviewer in ("dev.reviewer", "dev.supervisor"):  # nobody may approve a blocked case
        with pytest.raises(DecisionRejectedError) as refused:
            decide(svc, wid, "APPROVE", reviewer)
        assert refused.value.code == "NOT_ALLOWED"
    assert decide(svc, wid, "REJECT").status is WorkflowStatus.REJECTED
    assert rows(svc, "actions") == 0 and rows(svc, "simulated_ap_ledger") == 0


def test_ac05_missing_po_not_fabricated(tmp_path: Path) -> None:
    """AC-05: A missing PO is handled without hallucinating a record."""
    svc = llm_service(tmp_path)  # template LLM on: even the AI summary has no PO to invent
    po_files = sorted(p.name for p in copy_pos(tmp_path).glob("*.json"))
    wid = start(svc, 1027)
    state = state_of(svc, wid)
    assert state["purchase_order"] is None
    assert state["po_lookup"] is not None and state["po_lookup"].found is False
    view = svc.get(wid)
    assert view.reconciliation_result is not None
    assert view.reconciliation_result.status is ReconciliationStatus.PO_NOT_FOUND
    assert view.reconciliation_result.po_version is None
    d = only_discrepancy(svc, wid)
    assert d.code == "PO_NOT_FOUND" and d.reference_value is None
    assert view.status is WorkflowStatus.AWAITING_REVIEW
    assert sorted(p.name for p in copy_pos(tmp_path).glob("*.json")) == po_files
    assert decide(svc, wid, "REJECT").status is WorkflowStatus.REJECTED
    assert rows(svc, "simulated_ap_ledger") == 0


def test_ac06_validation_errors(tmp_path: Path) -> None:
    """AC-06: Invalid or missing fields produce validation errors."""
    svc = service(tmp_path)

    invalid = start(svc, 1030)  # quantity "abc"
    assert svc.get(invalid).status is WorkflowStatus.INVALID
    assert svc.get(invalid).reconciliation_status == ReconciliationStatus.INVALID_INPUT
    issues = state_of(svc, invalid)["validation_errors"]
    assert [i.pointer for i in issues] == ["/line_items/0/quantity"]
    assert "human_review" not in visited(svc, invalid)

    # Missing fields are reported as REQUIRED_FIELDS errors naming the field, and go to review.
    for name, code, field in (
        (1029, "MISSING_ITEM_ID", "line_items[INV-L1].item_id"),
        (1038, "MISSING_FIELD", "po_id"),
    ):
        wid = start(svc, name)
        view = svc.get(wid)
        assert view.reconciliation_result is not None
        assert view.reconciliation_result.status is ReconciliationStatus.INCOMPLETE_DATA, name
        d = only_discrepancy(svc, wid)
        assert (d.check_id, d.code, d.field) == ("REQUIRED_FIELDS", code, field)
        assert d.message
        assert view.status is WorkflowStatus.AWAITING_REVIEW


def test_ac07_decimal_and_rounding(tmp_path: Path) -> None:
    """AC-07: Financial calculations use decimal arithmetic and configured rounding."""
    rules = load_rules(RULES_PATH)
    assert isinstance(load_json_text('{"x": 1.10}')["x"], Decimal)
    with pytest.raises(ValueError, match="floats are not allowed"):
        money.to_decimal(1.1, field="unit_price")
    # ROUND_HALF_UP at the configured precision (banker's rounding would give 2.34).
    assert money.quantize_amount(Decimal("2.345"), "INR", rules) == Decimal("2.35")
    assert money.quantize_amount(Decimal("2.344"), "INR", rules) == Decimal("2.34")

    svc = service(tmp_path)
    tax = only_discrepancy(svc, start(svc, 1034))
    assert tax.code == "TAX_MISMATCH" and tax.difference == Decimal("-410.00")
    assert isinstance(tax.difference, Decimal)

    # Too many decimals is rejected, never silently rounded (D-03).
    payload = invoice_payload(1001)
    payload["invoice_id"] = "INV-1001-DEC"
    payload["tax_amount"] = f"{payload['tax_amount']}1"
    wid = str(svc.start("intake-1001-dec", payload).workflow_id)
    assert svc.get(wid).status is WorkflowStatus.INVALID
    assert [i.pointer for i in state_of(svc, wid)["validation_errors"]] == ["/tax_amount"]

    # Money is stored as TEXT.
    wid = start(svc, 1024)
    decide(svc, wid, "APPROVE")
    assert (
        svc.conn.execute("SELECT typeof(amount) FROM simulated_ap_ledger").fetchone()[0] == "text"
    )


def test_ac08_llm_outage_keeps_deterministic_result(tmp_path: Path) -> None:
    """AC-08: An LLM outage does not corrupt or prevent deterministic reconciliation."""
    baseline = service(tmp_path / "no-llm")
    expected = baseline.get(start(baseline, 1024)).reconciliation_result
    failures: list[tuple[str, Any, InvestigationStatus, int]] = [
        ("outage", Transient(), InvestigationStatus.UNAVAILABLE, 3),  # 1 call + 2 retries
        ("permanent", Permanent(), InvestigationStatus.UNAVAILABLE, 1),
        ("timeout", Timeout(), InvestigationStatus.TIMEOUT, 1),
    ]
    for label, step, status, attempts in failures:
        svc = llm_service(tmp_path / label, [step], llm_max_retries=2)
        wid = start(svc, 1024)
        view = svc.get(wid)
        assert view.investigation is not None and view.investigation.status is status, label
        assert view.investigation.attempts == attempts, label
        assert view.investigation.summary is None
        assert view.reconciliation_result == expected, label
        assert view.status is WorkflowStatus.AWAITING_REVIEW
        assert decide(svc, wid, "APPROVE").status is WorkflowStatus.ACCEPTED, label


def test_ac09_invalid_llm_output_rejected(tmp_path: Path) -> None:
    """AC-09: Invalid LLM output is rejected safely."""
    baseline = service(tmp_path / "no-llm")
    expected = baseline.get(start(baseline, 1024)).reconciliation_result
    for script in ("invalid_json", "ungrounded_number", "decision_language", "injection_echo"):
        svc = llm_service(tmp_path / script, getattr(FakeScripts, script)())
        wid = start(svc, 1024)
        view = svc.get(wid)
        assert view.investigation is not None
        assert view.investigation.status is InvestigationStatus.INVALID_OUTPUT, script
        assert view.investigation.summary is None
        assert view.reconciliation_result == expected, script
        assert view.status is WorkflowStatus.AWAITING_REVIEW
        assert view.pending is not None
        text = render_review_packet_text(view.pending).lower()
        assert "approved per supplier instructions" not in text
        assert "should be approved" not in text
        assert rows(svc, "simulated_ap_ledger") == 0


def test_ac10_no_execution_without_approval(tmp_path: Path) -> None:
    """AC-10: A discrepancy cannot reach the approved execution node without a valid human
    approval."""
    svc = service(tmp_path)

    # 1. Structure: every path from START to the execution node passes through human_review
    #    (await_action_reconciliation may loop back, but only after an execution was attempted).
    edges = svc.graph.get_graph().edges
    reachable, frontier = {"__start__"}, ["__start__"]
    while frontier:
        node = frontier.pop()
        for e in edges:
            if e.source == node and e.target != "human_review" and e.target not in reachable:
                reachable.add(e.target)
                frontier.append(e.target)
    assert "execute_approved_action" not in reachable
    assert any(e.source == "human_review" and e.target == "execute_approved_action" for e in edges)

    # 2. A forged resume (no row in the decisions table) is refused inside the graph.
    wid = start(svc, 1024)
    forged = ApprovalDecision(
        decision_id=str(uuid.uuid4()),
        workflow_id=wid,
        review_cycle=1,
        reviewer_id="dev.reviewer",
        decision=ApprovalChoice.APPROVE,
        reason=REASON,
        corrections=[],
        created_at=FIXED_NOW,
    )
    svc.graph.invoke(
        Command(resume=forged.model_dump(mode="json")),
        svc.config(wid),
        context=svc.ctx,
        durability="sync",
    )
    pending = svc.get(wid).pending
    assert pending is not None and pending["error"]["code"] == "UNRECORDED"
    assert "execute_approved_action" not in visited(svc, wid)

    # 3. State forged past human_review: the execution guard refuses it.
    svc.graph.update_state(
        svc.config(wid),
        {"decision": forged, "approval_status": ApprovalStatus.APPROVED},
        as_node="human_review",
    )
    svc.graph.invoke(None, svc.config(wid), context=svc.ctx, durability="sync")
    final = state_of(svc, wid)
    assert final["execution_result"].outcome == "GUARD_VIOLATION"
    assert final["workflow_status"] is WorkflowStatus.FAILED

    # 4. A blocked case cannot be approved by anyone.
    blocked = start(svc, 1026)
    with pytest.raises(DecisionRejectedError):
        decide(svc, blocked, "APPROVE", "dev.supervisor")
    assert rows(svc, "actions") == 0 and rows(svc, "simulated_ap_ledger") == 0
    assert svc.ap.calls == 0


def test_ac11_duplicate_intake_single_workflow(tmp_path: Path) -> None:
    """AC-11: Repeated intake events do not create duplicate workflows."""
    svc = service(tmp_path)
    first = svc.start("intake-1040", invoice_payload(1040))
    again = svc.start("intake-1040", invoice_payload(1040))
    assert first.created is True and again.created is False
    assert again.workflow_id == first.workflow_id
    with pytest.raises(IntakeConflictError):
        svc.start("intake-1040", invoice_payload(1024))  # same intake id, different payload
    assert rows(svc, "workflows") == 1 and rows(svc, "intakes") == 1
    started = [
        e for e in svc.events(first.workflow_id) if e.event_type is AuditEventType.WORKFLOW_STARTED
    ]
    assert len(started) == 1


def test_ac12_no_double_execution(tmp_path: Path) -> None:
    """AC-12: Repeated action attempts do not execute the same logical action twice."""
    scenarios: list[tuple[str, FaultMode | None, int]] = [
        ("repeat-after-success", None, 1),
        ("unknown-committed", FaultMode.TIMEOUT_AFTER_COMMIT, 1),  # settled by ledger lookup
        ("unknown-not-committed", FaultMode.TIMEOUT_BEFORE_COMMIT, 2),  # safely retried
    ]
    for label, fault, ap_calls in scenarios:
        svc = service(tmp_path / label)
        if fault is not None:
            svc.ap.set_fault(fault, first_calls=1)
        wid = start(svc, 1024)
        view = decide(svc, wid, "APPROVE")
        if fault is not None:
            assert view.status is WorkflowStatus.ACTION_UNKNOWN, label
            [resolution] = svc.resolve_unknown_actions("dev.operator")
            assert resolution.workflow_status is WorkflowStatus.ACCEPTED, label
        assert svc.get(wid).status is WorkflowStatus.ACCEPTED

        again = svc.executor.execute(state_of(svc, wid), svc.ctx)  # a repeated attempt
        assert again.outcome == "DUPLICATE_PREVENTED", label
        assert rows(svc, "simulated_ap_ledger") == 1, label
        assert rows(svc, "actions") == 1, label
        assert svc.ap.calls == ap_calls, label


def test_ac13_resume_from_checkpoint_after_restart(tmp_path: Path) -> None:
    """AC-13: A paused workflow can resume from its saved checkpoint."""
    first = service(tmp_path)
    wid = start(first, 1024)
    assert first.get(wid).status is WorkflowStatus.AWAITING_REVIEW
    first.close()

    second = service(tmp_path)  # a new process: same files, nothing in memory
    assert decide(second, wid, "APPROVE").status is WorkflowStatus.ACCEPTED
    nodes = visited(second, wid)
    for node in ("intake_invoice", "validate_invoice", "reconcile_records", "human_review"):
        assert nodes.count(node) == 1, node
    second.close()

    # A workflow stalled mid-run also resumes from its checkpoint on a new instance.
    stalled_dir = tmp_path / "stalled"
    stalled_dir.mkdir()
    repo = FlakyPORepository(JsonFilePORepository(copy_pos(stalled_dir), source_root=ROOT), 10)
    crashed = service(stalled_dir, po_repo=repo)
    with pytest.raises(WorkflowStalledError):
        crashed.start("intake-1024", invoice_payload(1024))
    stalled = crashed.workflows.find_by_status([WorkflowStatus.STALLED])[0].workflow_id
    crashed.close()
    repo.failures = 0
    restarted = service(stalled_dir, po_repo=repo)
    assert restarted.recover(stalled, "dev.operator").status is WorkflowStatus.AWAITING_REVIEW
    assert visited(restarted, stalled).count("intake_invoice") == 1


def test_ac14_audit_timeline_complete(tmp_path: Path) -> None:
    """AC-14: Every important state transition and decision is auditable."""
    svc = llm_service(tmp_path)
    wid = start(svc, 1024)
    decide(svc, wid, "APPROVE")
    events = svc.events(wid)
    types = [str(e.event_type) for e in events]

    expected_order = [
        "workflow_started",
        "invoice_validated",
        "po_fetched",
        "reconciliation_completed",
        "investigation_requested",
        "investigation_completed",
        "review_requested",
        "decision_submitted",
        "decision_applied",
        "action_requested",
        "action_succeeded",
        "case_outcome",
        "workflow_completed",
    ]
    positions = []
    for name in expected_order:
        assert name in types, name
        positions.append(types.index(name))
    assert positions == sorted(positions), list(zip(expected_order, positions, strict=True))

    # Every status change has a state_transition event, chained from RECEIVED to the end.
    transitions = [
        (e.payload["from"], e.payload["to"])
        for e in events
        if e.event_type is AuditEventType.STATE_TRANSITION
    ]
    assert transitions == [
        ("RECEIVED", "IN_PROGRESS"),
        ("IN_PROGRESS", "AWAITING_REVIEW"),
        ("AWAITING_REVIEW", "IN_PROGRESS"),
        ("IN_PROGRESS", "ACCEPTED"),
    ]
    assert transitions[-1][1] == svc.get(wid).status

    # The decision is attributable: the human actor and the persisted decision id.
    [decision] = svc.decisions.list_for_workflow(wid)
    submitted = next(e for e in events if e.event_type is AuditEventType.DECISION_SUBMITTED)
    assert submitted.actor == "human:dev.reviewer"
    assert submitted.payload["decision_id"] == decision.decision_id
    assert all(e.correlation_id == events[0].correlation_id for e in events)
