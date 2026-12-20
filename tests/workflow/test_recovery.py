"""T5.2: transient retries, stalled workflows and checkpoint-based recovery."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from procurement_worker import reconciliation
from procurement_worker.audit import AuditEventType
from procurement_worker.errors import (
    DecisionRejectedError,
    WorkflowStalledError,
    WorkflowStateError,
)
from procurement_worker.investigation import Investigator
from procurement_worker.llm import FakeLLMClient, Timeout
from procurement_worker.models import InvestigationStatus, WorkflowStatus
from procurement_worker.repository import FlakyPORepository, JsonFilePORepository
from tests.conftest import ROOT
from tests.support import copy_pos, fixed_clock, invoice_payload, make_service
from tests.support import test_settings as settings_for


def flaky(tmp_path: Path, failures: int) -> FlakyPORepository:
    return FlakyPORepository(JsonFilePORepository(copy_pos(tmp_path), source_root=ROOT), failures)


def started(svc: Any, wid: str) -> list[str]:
    return [
        str(e.payload["node"])
        for e in svc.events(wid)
        if e.event_type is AuditEventType.NODE_STARTED
    ]


def test_transient_po_failures_are_retried(tmp_path: Path) -> None:
    repo = flaky(tmp_path, 2)
    svc = make_service(tmp_path, po_repo=repo)
    res = svc.start("intake-1040", invoice_payload(1040))
    assert res.status is WorkflowStatus.RECONCILED
    failed = [e for e in svc.events(res.workflow_id) if e.event_type is AuditEventType.NODE_FAILED]
    assert [(e.payload["node"], e.payload["attempt"]) for e in failed] == [
        ("fetch_purchase_order", 1),
        ("fetch_purchase_order", 2),
    ]
    assert all(e.payload["error_class"] == "TransientRepositoryError" for e in failed)
    assert repo.calls == 3


def test_exhausted_retries_stall_then_recover(tmp_path: Path) -> None:
    repo = flaky(tmp_path, 10)
    svc = make_service(tmp_path, po_repo=repo)
    with pytest.raises(WorkflowStalledError):
        svc.start("intake-1040", invoice_payload(1040))
    wid = svc.workflows.find_by_status([WorkflowStatus.STALLED])[0].workflow_id
    view = svc.get(wid)
    assert view.status is WorkflowStatus.STALLED
    assert view.last_error and view.last_error.startswith("TransientRepositoryError")
    assert view.next_nodes == ("fetch_purchase_order",)

    repo.failures = 0
    view = svc.recover(wid, "dev.operator")
    assert view.status is WorkflowStatus.RECONCILED
    nodes = started(svc, wid)
    assert nodes.count("intake_invoice") == 1
    assert nodes.count("validate_invoice") == 1
    recovered = next(
        e for e in svc.events(wid) if e.event_type is AuditEventType.WORKFLOW_RECOVERED
    )
    assert recovered.actor == "operator:dev.operator"
    assert recovered.payload["from_status"] == "STALLED"


def test_crash_then_restart_then_recover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_compare = reconciliation.compare
    calls = {"n": 0}

    def crash_once(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated process crash in reconcile_records")
        return real_compare(*args, **kwargs)

    monkeypatch.setattr(reconciliation, "compare", crash_once)
    first = make_service(tmp_path)
    with pytest.raises(WorkflowStalledError):
        first.start("intake-1024", invoice_payload(1024))
    wid = first.workflows.find_by_status([WorkflowStatus.STALLED])[0].workflow_id
    first.close()

    second = make_service(tmp_path)  # a restarted process on the same files
    view = second.recover(wid, "dev.operator")
    assert view.status is WorkflowStatus.AWAITING_REVIEW
    nodes = started(second, wid)
    for node in (
        "intake_invoice",
        "validate_invoice",
        "fetch_purchase_order",
        "validate_purchase_order",
    ):
        assert nodes.count(node) == 1, node
    # The retried task keeps its task id, so node_started is recorded once (dedupe key);
    # the crash shows as node_failed, then the recovery run as node_completed.
    events = second.events(wid)
    failed = [e for e in events if e.event_type is AuditEventType.NODE_FAILED]
    completed = [
        e
        for e in events
        if e.event_type is AuditEventType.NODE_COMPLETED
        and e.payload["node"] == "reconcile_records"
    ]
    assert [e.payload["node"] for e in failed] == ["reconcile_records"]
    assert len(completed) == 1


def test_paused_workflows_are_refused(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = svc.start("intake-1024", invoice_payload(1024)).workflow_id
    with pytest.raises(WorkflowStateError, match="use decide"):
        svc.recover(wid, "dev.operator")
    done = svc.start("intake-1040", invoice_payload(1040)).workflow_id
    with pytest.raises(WorkflowStateError, match="RECONCILED"):
        svc.recover(done, "dev.operator")


def test_only_operators_may_recover(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = svc.start("intake-1040", invoice_payload(1040)).workflow_id
    with pytest.raises(DecisionRejectedError):
        svc.recover(wid, "dev.reviewer")


def test_recover_all_picks_up_only_idle_stalled_workflows(tmp_path: Path) -> None:
    from datetime import timedelta

    from tests.support import FIXED_NOW

    now = {"t": FIXED_NOW}
    repo = flaky(tmp_path, 10)
    svc = make_service(tmp_path, po_repo=repo, clock=lambda: now["t"])
    with pytest.raises(WorkflowStalledError):
        svc.start("intake-1040", invoice_payload(1040))
    repo.failures = 0
    assert svc.recover_all("dev.operator", older_than_minutes=5) == []  # not idle long enough
    now["t"] = FIXED_NOW + timedelta(minutes=10)
    [(_wid, status)] = svc.recover_all("dev.operator", older_than_minutes=5)
    assert status is WorkflowStatus.RECONCILED


def test_llm_timeout_is_recorded_not_hidden(tmp_path: Path) -> None:
    """PRD §10.3: an AI timeout degrades visibly; the case still pauses with a recorded status."""
    from procurement_worker.config import load_rules
    from tests.conftest import RULES_PATH

    settings = settings_for(
        worker_db_path=tmp_path / "w.sqlite3",
        checkpoint_db_path=tmp_path / "c.sqlite3",
        investigation_enabled=True,
    )
    investigator = Investigator(
        FakeLLMClient([Timeout()]), settings, load_rules(RULES_PATH), fixed_clock
    )
    svc = make_service(tmp_path, settings=settings, investigator=investigator)
    wid = svc.start("intake-1024", invoice_payload(1024)).workflow_id
    view = svc.get(wid)
    assert view.status is WorkflowStatus.AWAITING_REVIEW
    assert view.investigation.status is InvestigationStatus.TIMEOUT
    failed = [e for e in svc.events(wid) if e.event_type is AuditEventType.INVESTIGATION_FAILED]
    assert len(failed) == 1 and failed[0].payload["status"] == "TIMEOUT"
    assert svc.workflows.get(wid).status is WorkflowStatus.AWAITING_REVIEW
