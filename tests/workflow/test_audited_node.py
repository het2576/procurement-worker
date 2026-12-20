"""T2.1: @audited_node with real LangGraph retries and interrupts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, RetryPolicy, interrupt

from procurement_worker.audit import AuditEventType, InMemoryAuditLog, audited_node
from procurement_worker.state import WorkerContext, WorkflowState

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)


def _ctx(audit: InMemoryAuditLog) -> WorkerContext:
    return WorkerContext(
        settings=None,  # type: ignore[arg-type]
        rules=None,  # type: ignore[arg-type]
        reviewers=None,  # type: ignore[arg-type]
        po_repo=None,  # type: ignore[arg-type]
        audit=audit,
        clock=lambda: NOW,
    )


def _types(audit: InMemoryAuditLog) -> list[AuditEventType]:
    return [e.event_type for e in audit.list_events("wf-1")]


def test_retry_records_each_failure_once_and_one_start() -> None:
    calls = {"n": 0}

    @audited_node("flaky")
    def flaky(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("temporary")
        return {"route_reason": "worked on retry"}

    builder = StateGraph(WorkflowState, context_schema=WorkerContext)
    builder.add_node(
        "flaky",
        flaky,
        retry_policy=RetryPolicy(
            max_attempts=3, initial_interval=0.01, jitter=False, retry_on=ConnectionError
        ),
    )
    builder.add_edge(START, "flaky")
    builder.add_edge("flaky", END)
    graph = builder.compile(checkpointer=InMemorySaver())

    audit = InMemoryAuditLog(lambda: NOW)
    final = graph.invoke(
        {"workflow_id": "wf-1"},
        {"configurable": {"thread_id": "t1"}},
        context=_ctx(audit),
    )
    assert _types(audit) == [
        AuditEventType.NODE_STARTED,
        AuditEventType.NODE_FAILED,
        AuditEventType.NODE_COMPLETED,
    ]
    events = audit.list_events("wf-1")
    assert events[1].payload["attempt"] == 1
    assert events[1].payload["error_class"] == "ConnectionError"
    assert events[2].payload["attempt"] == 2
    assert events[2].payload["route_reason"] == "worked on retry"
    assert final["audit_event_ids"] == [events[0].event_id, events[2].event_id]


def test_interrupt_is_not_a_failure_and_start_is_not_duplicated() -> None:
    @audited_node("pause")
    def pause(state: WorkflowState, runtime: Runtime[WorkerContext]) -> dict[str, Any]:
        answer = interrupt({"type": "QUESTION"})
        return {"route_reason": f"answered {answer}"}

    builder = StateGraph(WorkflowState, context_schema=WorkerContext)
    builder.add_node("pause", pause)
    builder.add_edge(START, "pause")
    builder.add_edge("pause", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    audit = InMemoryAuditLog(lambda: NOW)
    config: Any = {"configurable": {"thread_id": "t2"}}

    paused = graph.invoke({"workflow_id": "wf-1"}, config, context=_ctx(audit))
    assert "__interrupt__" in paused
    assert _types(audit) == [AuditEventType.NODE_STARTED]

    graph.invoke(Command(resume="yes"), config, context=_ctx(audit))
    assert _types(audit) == [AuditEventType.NODE_STARTED, AuditEventType.NODE_COMPLETED]
    assert audit.list_events("wf-1")[1].payload["route_reason"] == "answered yes"
