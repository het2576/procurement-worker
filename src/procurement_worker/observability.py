"""JSON logging, correlation context, timeline rendering (PRD §16, §33.4).

Logs never contain payloads, prompts or secrets: only IDs, event types, node names, counts and
durations. The workflow timeline is built from the append-only audit events and answers the nine
§16 questions with the data, using the §33.4 mapping.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TextIO

from procurement_worker.audit import AuditEvent, AuditEventType

if TYPE_CHECKING:
    from procurement_worker.config import Settings
    from procurement_worker.repository import IntakeRecord
    from procurement_worker.service import WorkflowView

PACKAGE_LOGGER = "procurement_worker"
LOG_FIELDS = ("workflow_id", "correlation_id", "node", "event_type", "duration_ms")

_workflow_id: ContextVar[str | None] = ContextVar("pw_workflow_id", default=None)
_correlation_id: ContextVar[str | None] = ContextVar("pw_correlation_id", default=None)


# =================================================================================================
# Logging
# =================================================================================================


@contextmanager
def log_context(
    *, workflow_id: str | None = None, correlation_id: str | None = None
) -> Generator[None]:
    """Bind ``workflow_id`` / ``correlation_id`` to every log record in this context."""
    tokens = []
    if workflow_id is not None:
        tokens.append((_workflow_id, _workflow_id.set(workflow_id)))
    if correlation_id is not None:
        tokens.append((_correlation_id, _correlation_id.set(correlation_id)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def _fields(record: logging.LogRecord) -> dict[str, Any]:
    values: dict[str, Any] = {
        "workflow_id": getattr(record, "workflow_id", None) or _workflow_id.get(),
        "correlation_id": getattr(record, "correlation_id", None) or _correlation_id.get(),
    }
    for name in LOG_FIELDS[2:]:
        values[name] = getattr(record, name, None)
    return {k: v for k, v in values.items() if v is not None}


class JsonFormatter(logging.Formatter):
    """One JSON object per line with the §33.4 fields."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            **_fields(record),
        }
        if record.exc_info and record.exc_info[0] is not None:
            entry["error_class"] = record.exc_info[0].__name__  # never the traceback's locals
        return json.dumps(entry, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="seconds")
        extra = " ".join(f"{k}={v}" for k, v in _fields(record).items())
        return f"{ts} {record.levelname:<7} {record.name}: {record.getMessage()} {extra}".rstrip()


class _StderrHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Writes to the *current* ``sys.stderr`` (test runners swap it)."""

    _pw_handler = True

    def __init__(self) -> None:
        super().__init__(sys.stderr)

    @property  # type: ignore[override]
    def stream(self) -> TextIO:
        return sys.stderr

    @stream.setter
    def stream(self, _value: TextIO) -> None:
        pass


def configure_logging(settings: Settings) -> logging.Logger:
    """Configure the package logger from ``PW_LOG_LEVEL`` / ``PW_LOG_FORMAT``; idempotent."""
    logger = logging.getLogger(PACKAGE_LOGGER)
    for handler in list(logger.handlers):
        if getattr(handler, "_pw_handler", False):
            logger.removeHandler(handler)
    handler = _StderrHandler()
    handler.setFormatter(JsonFormatter() if settings.log_format == "json" else TextFormatter())
    logger.addHandler(handler)
    logger.setLevel(settings.log_level.upper())
    return logger


# =================================================================================================
# Timeline
# =================================================================================================


@dataclass(frozen=True)
class TimelineRow:
    time: str
    actor: str
    event: str
    node: str
    detail: str
    payload: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)


def _short(value: Any, limit: int = 60) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _detail(event_type: str, p: Mapping[str, Any]) -> str:
    """A short, payload-safe summary of one event."""
    if event_type == "state_transition":
        return f"{p.get('from')} → {p.get('to')}: {_short(p.get('reason', ''), 50)}"
    if event_type == "node_started":
        return f"attempt {p.get('attempt')}"
    if event_type == "node_completed":
        return f"{p.get('duration_ms')} ms — {_short(p.get('route_reason') or '', 60)}"
    if event_type == "node_failed":
        return f"attempt {p.get('attempt')}: {p.get('error_class')}"
    if event_type == "workflow_started":
        return f"intake {p.get('intake_id')} (rules {p.get('rules_version')})"
    if event_type == "invoice_validated":
        return f"{p.get('invoice_id')} v{p.get('invoice_version')} → PO {p.get('po_id')}"
    if event_type == "po_fetched":
        return f"{p.get('po_id')} v{p.get('version')} from {p.get('source')}"
    if event_type == "reconciliation_completed":
        checks = p.get("checks") or []
        found = len(p.get("discrepancy_ids") or [])
        return f"{p.get('status')}: {len(checks)} checks, {found} discrepancies"
    if event_type.startswith("investigation_"):
        parts = [str(p.get(k)) for k in ("status", "provider", "model") if p.get(k) is not None]
        if p.get("attempts") is not None:
            parts.append(f"attempts {p.get('attempts')}")
        return " ".join(parts) or str(p.get("prompt_version", ""))
    if event_type == "review_requested":
        return f"{p.get('reconciliation_status')}, cycle {p.get('review_cycle')}"
    if event_type.startswith("decision_"):
        return f"{p.get('decision')} (cycle {p.get('review_cycle')})" + (
            f": {p.get('code')}" if p.get("code") else ""
        )
    if event_type.startswith("action_") or event_type == "duplicate_execution_prevented":
        parts = [f"{k} {p.get(k)}" for k in ("attempt", "finding", "external_ref") if p.get(k)]
        return ", ".join(parts)
    if event_type == "case_outcome":
        execution = p.get("execution") or {}
        return (
            f"{p.get('reconciliation_status')} / {p.get('decision')} / {execution.get('outcome')}"
        )
    if event_type in ("workflow_completed", "workflow_failed"):
        return str(p.get("status", ""))
    scalars = [f"{k}={_short(v, 30)}" for k, v in p.items() if isinstance(v, str | int | bool)]
    return ", ".join(scalars[:3])


def build_timeline(events: Iterable[AuditEvent]) -> list[TimelineRow]:
    """One row per audit event, in order."""
    rows = []
    for e in events:
        event_type = str(e.event_type)
        rows.append(
            TimelineRow(
                time=e.timestamp.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
                actor=e.actor,
                event=event_type,
                node=str(e.payload.get("node", "")),
                detail=_detail(event_type, e.payload),
                payload=e.payload,
            )
        )
    return rows


def _of(rows: list[TimelineRow], *types: AuditEventType) -> list[TimelineRow]:
    wanted = {str(t) for t in types}
    return [r for r in rows if r.event in wanted]


NEXT_STEPS = {
    "AWAITING_REVIEW": "a reviewer decides: `procurement-worker review WORKFLOW_ID --reviewer ID`",
    "AWAITING_INFORMATION": "a reviewer provides the information: `provide-info`",
    "ACTION_UNKNOWN": "an operator reconciles the action: `reconcile-actions --operator ID`",
    "STALLED": "an operator recovers it: `recover --operator ID --workflow-id WORKFLOW_ID`",
    "IN_PROGRESS": "none while running; if it stays IN_PROGRESS, an operator may recover it",
}


def answer_questions(
    rows: list[TimelineRow], view: WorkflowView, intake: IntakeRecord | None = None
) -> list[tuple[str, list[str]]]:
    """The nine PRD §16 questions, each answered from audit events and the workflow view."""
    E = AuditEventType
    answers: list[tuple[str, list[str]]] = []

    lines = []
    if intake is not None:
        lines.append(
            f"Intake {intake.intake_id} received {intake.received_at}; "
            f"payload sha256 {intake.payload_sha256[:16]}…"
        )
    for r in _of(rows, E.WORKFLOW_STARTED):
        lines.append(f"workflow_started at {r.time}: {r.detail}")
    answers.append(("What input started this workflow?", lines or ["no record"]))

    completed = {
        (str(r.payload.get("node")), r.payload.get("attempt")): r
        for r in _of(rows, E.NODE_COMPLETED)
    }
    lines = []
    for r in _of(rows, E.NODE_STARTED):
        done = completed.get((r.node, r.payload.get("attempt")))
        took = f", {done.payload.get('duration_ms')} ms" if done else ", not completed"
        lines.append(f"{r.time} {r.node}{took}")
    for r in _of(rows, E.NODE_FAILED):
        lines.append(f"{r.time} {r.node} FAILED attempt {r.payload.get('attempt')}: {r.detail}")
    answers.append(("Which node ran and when?", lines or ["no nodes ran"]))

    lines = []
    result = view.reconciliation_result
    if result is not None:
        lines.append(f"Rules {result.rules_version}; PO version {result.po_version}")
        for c in result.checks:
            values = f"invoice {c.invoice_value} vs reference {c.reference_value}"
            diff = f", difference {c.difference}" if c.difference is not None else ""
            lines.append(f"{c.check_id}:{c.scope} {c.outcome} — {values}{diff}")
    elif view.reconciliation_status:
        lines.append(f"No comparison: {view.reconciliation_status} (input failed validation)")
    answers.append(("What data did each deterministic check compare?", lines or ["none"]))

    lines = []
    for r in _of(
        rows, E.INVESTIGATION_REQUESTED, E.INVESTIGATION_COMPLETED, E.INVESTIGATION_FAILED
    ):
        p = r.payload
        if r.event == str(E.INVESTIGATION_REQUESTED):
            lines.append(
                f"{r.time} requested: {p.get('provider')}/{p.get('model')}, prompt "
                f"{p.get('prompt_version')}, input sha256 {str(p.get('input_sha256'))[:16]}…, "
                f"timeout {p.get('timeout_s')} s"
            )
        else:
            lines.append(
                f"{r.time} {p.get('status')}: attempts {p.get('attempts')}, latency "
                f"{p.get('latency_ms')} ms"
                + (f", error {p.get('error')}" if p.get("error") else "")
            )
    if not lines:
        lines.append("No model call (no investigation was needed or it is disabled).")
    answers.append(("Which model call occurred, with what task and outcome?", lines))

    lines = [
        f"{r.node}: {r.payload.get('route_reason')}"
        for r in _of(rows, E.NODE_COMPLETED)
        if r.payload.get("route_reason")
    ]
    answers.append(("Why was a route selected?", lines or ["no routing decisions recorded"]))

    pauses = _of(
        rows,
        E.REVIEW_REQUESTED,
        E.INFORMATION_REQUESTED,
        E.ACTION_OUTCOME_UNKNOWN,
        E.WORKFLOW_STALLED,
    )
    lines = [f"{r.time} {r.event}: {r.detail}" for r in pauses]
    lines += [
        f"{r.time} {r.detail}"
        for r in _of(rows, E.STATE_TRANSITION)
        if str(r.payload.get("to", "")).startswith(("AWAITING", "ACTION_UNKNOWN", "STALLED"))
    ]
    answers.append(("Why did the workflow pause?", lines or ["it did not pause"]))

    lines = []
    for r in _of(rows, E.DECISION_SUBMITTED, E.DECISION_APPLIED, E.DECISION_REFUSED):
        lines.append(f"{r.time} {r.event} by {r.actor}: {r.detail}")
    if view.decision is not None:
        d = view.decision
        lines.append(
            f"Recorded decision {d.decision_id}: {d.decision} — reason: {_short(d.reason)}"
        )
    answers.append(("Who approved or rejected the proposed action?", lines or ["no decision"]))

    requested = _of(rows, E.ACTION_REQUESTED)
    duplicates = _of(rows, E.DUPLICATE_EXECUTION_PREVENTED)
    lines = [f"{len(requested)} action attempt(s) requested"]
    if view.execution_result is not None:
        x = view.execution_result
        lines.append(
            f"Outcome {x.outcome}; action {x.action_id}; attempts {x.attempts}; "
            f"idempotency key {x.idempotency_key}; external ref {x.external_ref}"
        )
    for r in _of(rows, E.ACTION_FAILED, E.ACTION_OUTCOME_UNKNOWN, E.ACTION_RECONCILED):
        lines.append(f"{r.time} {r.event}: {r.detail}")
    lines.append(f"{len(duplicates)} duplicate execution(s) prevented")
    answers.append(("Was an action attempted more than once?", lines))

    status = str(view.status)
    lines = [f"Status {status}" + (" (ESCALATED: review overdue)" if view.escalated else "")]
    if view.pending is not None:
        lines.append(f"Pending: {view.pending.get('type')}")
    lines.append("Next step: " + NEXT_STEPS.get(status, "none — the workflow is finished"))
    answers.append(("What is the current status and next required step?", lines))
    return answers


def render_timeline(
    rows: list[TimelineRow], view: WorkflowView, *, intake: IntakeRecord | None = None
) -> str:
    """The timeline table followed by the nine §16 questions and their answers."""
    out = [f"Workflow {view.workflow_id} — {view.status}", ""]
    widths = (19, 24, 28, 24)
    header = ("TIME", "ACTOR", "EVENT", "NODE")
    out.append("  ".join(h.ljust(w) for h, w in zip(header, widths, strict=True)) + "  DETAIL")
    for r in rows:
        cells = (r.time, _short(r.actor, 24), r.event, r.node)
        line = "  ".join(c.ljust(w) for c, w in zip(cells, widths, strict=True))
        out.append(f"{line}  {r.detail}".rstrip())
    out += ["", "Questions (PRD §16)", ""]
    for n, (question, lines) in enumerate(answer_questions(rows, view, intake), 1):
        out.append(f"{n}. {question}")
        out += [f"   - {line}" for line in lines]
    return "\n".join(out) + "\n"
