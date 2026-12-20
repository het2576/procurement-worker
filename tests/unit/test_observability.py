"""T6.2: structured logs and the workflow timeline (PRD §16, §33.4)."""

from __future__ import annotations

import io
import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest

from procurement_worker.observability import (
    JsonFormatter,
    build_timeline,
    configure_logging,
    log_context,
    render_timeline,
)
from tests.support import invoice_payload, make_service
from tests.support import test_settings as settings_for

QUESTIONS = [
    "1. What input started this workflow?",
    "2. Which node ran and when?",
    "3. What data did each deterministic check compare?",
    "4. Which model call occurred, with what task and outcome?",
    "5. Why was a route selected?",
    "6. Why did the workflow pause?",
    "7. Who approved or rejected the proposed action?",
    "8. Was an action attempted more than once?",
    "9. What is the current status and next required step?",
]


def approved_1024(tmp_path: Path) -> tuple[Any, str]:
    settings = settings_for(
        investigation_enabled=True,
        worker_db_path=tmp_path / "worker.sqlite3",
        checkpoint_db_path=tmp_path / "checkpoints.sqlite3",
    )
    svc = make_service(tmp_path, settings=settings)
    wid = svc.start("intake-1024", invoice_payload(1024)).workflow_id
    svc.submit_decision(
        wid,
        {
            "reviewer_id": "dev.reviewer",
            "decision": "APPROVE",
            "reason": "Warehouse confirmed the extra units.",
            "review_cycle": 1,
        },
    )
    return svc, wid


def section(text: str, number: int) -> str:
    start = text.index(QUESTIONS[number - 1])
    end = text.index(QUESTIONS[number]) if number < len(QUESTIONS) else len(text)
    return text[start:end]


def test_timeline_answers_all_nine_questions(tmp_path: Path) -> None:
    svc, wid = approved_1024(tmp_path)
    rows = build_timeline(svc.events(wid))
    text = render_timeline(rows, svc.get(wid), intake=svc.intakes.get_by_workflow(wid))

    for question in QUESTIONS:
        assert question in text
    intake = svc.intakes.get_by_workflow(wid)
    assert f"payload sha256 {intake.payload_sha256[:16]}" in section(text, 1)
    assert "intake intake-1024" in section(text, 1)
    assert "reconcile_records" in section(text, 2) and "complete_workflow" in section(text, 2)
    assert "QUANTITY:INV-L1 FAIL — invoice 100 vs reference 90, difference 10" in section(text, 3)
    q4 = section(text, 4)
    assert "fake/template-fake-v1" in q4 and "investigation.v1" in q4 and "COMPLETED" in q4
    assert "route_for_review: DISCREPANCY requires a human decision" in section(text, 5)
    assert "review_requested: DISCREPANCY, cycle 1" in section(text, 6)
    q7 = section(text, 7)
    assert "decision_submitted by human:dev.reviewer: APPROVE" in q7
    assert "reason: Warehouse confirmed the extra units." in q7
    q8 = section(text, 8)
    assert "1 action attempt(s) requested" in q8 and "attempts 1" in q8
    assert "0 duplicate execution(s) prevented" in q8
    q9 = section(text, 9)
    assert "Status ACCEPTED" in q9 and "none — the workflow is finished" in q9


def test_timeline_has_one_row_per_event(tmp_path: Path) -> None:
    svc, wid = approved_1024(tmp_path)
    events = svc.events(wid)
    rows = build_timeline(events)
    assert [r.event for r in rows] == [str(e.event_type) for e in events]
    transitions = [r.detail for r in rows if r.event == "state_transition"]
    assert transitions[0].startswith("RECEIVED → IN_PROGRESS")
    assert transitions[-1].startswith("IN_PROGRESS → ACCEPTED")


def test_paused_case_names_the_next_step(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = svc.start("intake-1026", invoice_payload(1026)).workflow_id
    text = render_timeline(build_timeline(svc.events(wid)), svc.get(wid))
    q9 = section(text, 9)
    assert "Status AWAITING_REVIEW" in q9 and "Pending: REVIEW_REQUIRED" in q9
    assert "procurement-worker review" in q9
    assert "No model call" in section(text, 4)  # investigation disabled
    assert "no decision" in section(text, 7)


def test_invalid_case_explains_missing_comparison(tmp_path: Path) -> None:
    svc = make_service(tmp_path)
    wid = svc.start("intake-1030", invoice_payload(1030)).workflow_id
    text = render_timeline(build_timeline(svc.events(wid)), svc.get(wid))
    assert "No comparison: INVALID_INPUT" in section(text, 3)


# ---- logging ---------------------------------------------------------------------------------


def test_json_log_lines_carry_context_fields() -> None:
    record = logging.LogRecord(
        "procurement_worker.x", logging.INFO, __file__, 1, "hi %s", ("x",), None
    )
    record.node = "reconcile_records"
    record.duration_ms = 4
    with log_context(workflow_id="wf-1", correlation_id="corr-1"):
        entry = json.loads(JsonFormatter().format(record))
    assert entry["msg"] == "hi x" and entry["level"] == "INFO"
    assert entry["workflow_id"] == "wf-1" and entry["correlation_id"] == "corr-1"
    assert entry["node"] == "reconcile_records" and entry["duration_ms"] == 4
    assert entry["ts"].endswith("+00:00")
    # The context is reset afterwards.
    assert "workflow_id" not in json.loads(JsonFormatter().format(record))


def test_audit_events_are_logged_without_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)
    logger = configure_logging(settings_for(log_level="DEBUG", log_format="json"))
    try:
        svc = make_service(tmp_path)
        wid = svc.start("intake-1024", invoice_payload(1024)).workflow_id
    finally:
        logger.setLevel(logging.WARNING)
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert lines, "no log lines written"
    started = [x for x in lines if x.get("event_type") == "workflow_started"]
    assert started and started[0]["workflow_id"] == wid and started[0]["correlation_id"]
    completed = [x for x in lines if x.get("event_type") == "node_completed"]
    assert completed and all("node" in x and "duration_ms" in x for x in completed)
    text = stream.getvalue()
    assert "Industrial components" not in text  # invoice text never reaches the logs
    assert "50000.00" not in text  # nor amounts


def test_configure_logging_is_idempotent() -> None:
    logger = configure_logging(settings_for(log_format="text"))
    configure_logging(settings_for(log_format="json"))
    ours = [h for h in logger.handlers if getattr(h, "_pw_handler", False)]
    assert len(ours) == 1 and isinstance(ours[0].formatter, JsonFormatter)
    logger.setLevel(logging.WARNING)
