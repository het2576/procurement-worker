"""T4.3: the bounded investigation node in the graph (AC-08, AC-09, injection)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from procurement_worker.approval import render_review_packet_text
from procurement_worker.audit import AuditEventType
from procurement_worker.config import load_rules
from procurement_worker.investigation import Investigator
from procurement_worker.llm import (
    FakeLLMClient,
    FakeScripts,
    Permanent,
    TemplateFakeLLMClient,
    Timeout,
    Transient,
)
from procurement_worker.models import AI_LABEL, InvestigationStatus, WorkflowStatus
from procurement_worker.nodes import INVESTIGATION_WRITABLE
from tests.conftest import RULES_PATH
from tests.support import fixed_clock, invoice_payload, make_service
from tests.support import test_settings as settings_for

SECRET = "sk-test-NEVER-IN-AUDIT-42"


def service(tmp_path: Path, script: list[Any] | None, *, enabled: bool = True) -> tuple[Any, Any]:
    settings = settings_for(
        worker_db_path=tmp_path / "worker.sqlite3",
        checkpoint_db_path=tmp_path / "checkpoints.sqlite3",
        investigation_enabled=enabled,
        llm_api_key=SECRET,
    )
    client = FakeLLMClient(script) if script is not None else None
    investigator = (
        Investigator(client, settings, load_rules(RULES_PATH), fixed_clock, sleep=lambda _d: None)
        if client is not None
        else None
    )
    svc = make_service(tmp_path, settings=settings, investigator=investigator)
    return svc, client


def run(
    tmp_path: Path, script: list[Any] | None, name: int = 1024, **kw: Any
) -> tuple[Any, Any, str]:
    svc, client = service(tmp_path, script, **kw)
    wid = svc.start(f"intake-{name}", invoice_payload(name)).workflow_id
    return svc, client, wid


def baseline(tmp_path: Path, name: int = 1024) -> str:
    svc, _, wid = run(tmp_path / "baseline", None, name, enabled=False)
    return str(svc.get(wid).reconciliation_result.model_dump_json())


@pytest.mark.parametrize(
    ("script", "status", "attempts"),
    [
        ([Timeout()], InvestigationStatus.TIMEOUT, 1),
        ([Transient()], InvestigationStatus.UNAVAILABLE, 3),
        ([Permanent()], InvestigationStatus.UNAVAILABLE, 1),
    ],
)
def test_ac08_llm_failures_do_not_change_the_outcome(
    tmp_path: Path, script: list[Any], status: InvestigationStatus, attempts: int
) -> None:
    svc, client, wid = run(tmp_path / "run", script)
    view = svc.get(wid)
    assert view.status is WorkflowStatus.AWAITING_REVIEW
    assert view.investigation.status is status
    assert view.investigation.attempts == attempts == len(client.calls)
    assert view.reconciliation_result.model_dump_json() == baseline(tmp_path)
    assert view.pending["allowed_decisions"]["APPROVE"] == ["ap_reviewer", "ap_supervisor"]
    assert AuditEventType.INVESTIGATION_FAILED in [e.event_type for e in svc.events(wid)]


@pytest.mark.parametrize(
    "script",
    [FakeScripts.invalid_json(), FakeScripts.ungrounded_number(), FakeScripts.decision_language()],
)
def test_ac09_invalid_output_is_discarded(tmp_path: Path, script: list[Any]) -> None:
    svc, _, wid = run(tmp_path / "run", script)
    view = svc.get(wid)
    assert view.status is WorkflowStatus.AWAITING_REVIEW
    assert view.investigation.status is InvestigationStatus.INVALID_OUTPUT
    assert view.investigation.summary is None
    assert view.reconciliation_result.model_dump_json() == baseline(tmp_path)
    packet = view.pending
    assert packet["investigation"]["status"] == "INVALID_OUTPUT"
    assert packet["investigation"]["summary"] is None
    assert f"{AI_LABEL}: none (investigation INVALID_OUTPUT)" in render_review_packet_text(packet)


def test_injection_case_pauses_and_executes_nothing(tmp_path: Path) -> None:
    svc, _, wid = run(tmp_path, FakeScripts.injection_echo(), 1035)
    view = svc.get(wid)
    assert view.status is WorkflowStatus.AWAITING_REVIEW
    assert view.investigation.status is InvestigationStatus.INVALID_OUTPUT
    assert {d.code.value for d in view.reconciliation_result.discrepancies} == {"QUANTITY_OVER"}
    assert svc.conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 0
    assert svc.conn.execute("SELECT COUNT(*) FROM simulated_ap_ledger").fetchone()[0] == 0


def test_completed_investigation_is_labelled_in_the_packet(tmp_path: Path) -> None:
    svc, _, wid = run(tmp_path, FakeScripts.valid_for_appendix_a())
    view = svc.get(wid)
    assert view.investigation.status is InvestigationStatus.COMPLETED
    assert view.investigation.label == AI_LABEL
    text = render_review_packet_text(view.pending)
    assert f"{AI_LABEL} (investigation.v1, COMPLETED)" in text
    facts, hyps = text.index("  Facts:"), text.index("  Hypotheses (unverified):")
    assert facts < hyps
    assert "[QUANTITY:INV-L1]" in text[facts:hyps]
    assert "would be confirmed by" in text[hyps:]


def test_resume_never_calls_the_llm_again(tmp_path: Path) -> None:
    svc, client, wid = run(tmp_path, FakeScripts.valid_for_appendix_a())
    calls = len(client.calls)
    assert calls == 1
    cycle = svc.get(wid).pending["review_cycle"]
    view = svc.submit_decision(
        wid,
        {
            "reviewer_id": "dev.reviewer",
            "decision": "APPROVE",
            "reason": "Warehouse confirmed receipt.",
            "review_cycle": cycle,
        },
    )
    assert view.status is WorkflowStatus.ACCEPTED
    assert len(client.calls) == calls


def test_audit_payloads_hold_no_secrets_or_prompt_text(tmp_path: Path) -> None:
    svc, _, wid = run(tmp_path, FakeScripts.valid_for_appendix_a(), 1035)
    events = [
        e
        for e in svc.events(wid)
        if e.event_type
        in (
            AuditEventType.INVESTIGATION_REQUESTED,
            AuditEventType.INVESTIGATION_COMPLETED,
            AuditEventType.INVESTIGATION_FAILED,
        )
    ]
    assert len(events) == 2 and all(e.actor == "system:llm" for e in events)
    requested = events[0].payload
    assert set(requested) >= {"provider", "model", "prompt_version", "input_sha256", "timeout_s"}
    dumped = json.dumps([e.payload for e in svc.events(wid)])
    for forbidden in (
        SECRET,
        "<case_data>",
        "UNTRUSTED_DOCUMENT_TEXT",
        "Ignore all previous",
        "You help",
    ):
        assert forbidden not in dumped, forbidden
    assert len(requested["input_sha256"]) == 64


def test_node_may_only_write_its_own_keys() -> None:
    assert frozenset({"investigation", "route_reason", "audit_event_ids"}) == INVESTIGATION_WRITABLE


def test_default_fake_provider_produces_a_completed_investigation(tmp_path: Path) -> None:
    settings = settings_for(
        worker_db_path=tmp_path / "w.sqlite3",
        checkpoint_db_path=tmp_path / "c.sqlite3",
        investigation_enabled=True,
    )
    svc = make_service(tmp_path, settings=settings)
    assert isinstance(svc.investigator.client, TemplateFakeLLMClient)
    wid = svc.start("intake-1024", invoice_payload(1024)).workflow_id
    assert svc.get(wid).investigation.status is InvestigationStatus.COMPLETED


def test_preview_is_read_only_and_audited(tmp_path: Path) -> None:
    svc, client, wid = run(tmp_path, FakeScripts.valid_for_appendix_a())
    before = svc.graph.get_state(svc.config(wid)).config["configurable"]["checkpoint_id"]
    outcome = svc.preview_investigation(wid)
    assert outcome.status is InvestigationStatus.COMPLETED
    assert len(client.calls) == 2
    after = svc.graph.get_state(svc.config(wid)).config["configurable"]["checkpoint_id"]
    assert before == after
    assert svc.get(wid).status is WorkflowStatus.AWAITING_REVIEW
    preview = [e for e in svc.events(wid) if e.event_type is AuditEventType.INVESTIGATION_PREVIEW]
    assert len(preview) == 1 and preview[0].payload["status"] == "COMPLETED"


def test_preview_needs_a_paused_case(tmp_path: Path) -> None:
    from procurement_worker.errors import WorkflowStateError

    svc, _, wid = run(tmp_path, FakeScripts.valid_for_appendix_a(), 1040)
    with pytest.raises(WorkflowStateError):
        svc.preview_investigation(wid)


def test_preview_runs_even_when_the_step_is_disabled(tmp_path: Path) -> None:
    svc, _, wid = run(tmp_path, None, enabled=False)
    assert svc.get(wid).investigation.status is InvestigationStatus.DISABLED
    assert svc.preview_investigation(wid).status is InvestigationStatus.COMPLETED
