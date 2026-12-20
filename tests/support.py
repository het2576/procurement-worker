"""Shared builders for node, graph and service tests."""

from __future__ import annotations

import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langgraph.runtime import ExecutionInfo, Runtime

from procurement_worker.audit import AuditEvent, AuditEventType, InMemoryAuditLog
from procurement_worker.config import (
    ReviewerRegistry,
    RulesConfig,
    Settings,
    load_reviewers,
    load_rules,
)
from procurement_worker.graph import build_graph
from procurement_worker.ingestion import load_json_file
from procurement_worker.repository import JsonFilePORepository, PurchaseOrderRepository
from procurement_worker.state import WorkerContext, WorkflowState
from tests.conftest import INVOICES, POS, REVIEWERS_PATH, ROOT, RULES_PATH

FIXED_NOW = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)


def fixed_clock() -> datetime:
    return FIXED_NOW


def test_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"investigation_enabled": False, "llm_provider": "fake"}
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def copy_pos(tmp_path: Path) -> Path:
    target = tmp_path / "purchase_orders"
    if not target.exists():
        shutil.copytree(POS, target)
    return target


def make_ctx(
    tmp_path: Path,
    *,
    po_repo: PurchaseOrderRepository | None = None,
    rules: RulesConfig | None = None,
    reviewers: ReviewerRegistry | None = None,
    settings: Settings | None = None,
    **extra: Any,
) -> WorkerContext:
    rules = rules or load_rules(RULES_PATH)
    return WorkerContext(
        settings=settings or test_settings(),
        rules=rules,
        reviewers=reviewers or load_reviewers(REVIEWERS_PATH, rules),
        po_repo=po_repo or JsonFilePORepository(copy_pos(tmp_path), source_root=ROOT),
        audit=extra.pop("audit", None) or InMemoryAuditLog(fixed_clock),
        clock=fixed_clock,
        **extra,
    )


def runtime_for(ctx: WorkerContext, task_id: str | None = None) -> Runtime[WorkerContext]:
    return Runtime(
        context=ctx,
        execution_info=ExecutionInfo(
            checkpoint_id="c", checkpoint_ns="", task_id=task_id or str(uuid.uuid4())
        ),
    )


def invoice_payload(name: str | int) -> dict[str, Any]:
    return load_json_file(INVOICES / f"invoice_{name}.json")


def initial_state(name: str | int, workflow_id: str = "wf-test") -> WorkflowState:
    return {
        "workflow_id": workflow_id,
        "intake_id": f"intake-{name}",
        "correlation_id": "corr-test",
        "raw_invoice": invoice_payload(name),
    }


def visited(events: list[AuditEvent]) -> list[str]:
    return [str(e.payload["node"]) for e in events if e.event_type is AuditEventType.NODE_STARTED]


def run_case(
    name: str | int, ctx: WorkerContext, workflow_id: str = "wf-test"
) -> tuple[dict[str, Any], list[AuditEvent], list[str]]:
    graph = build_graph()
    final = graph.invoke(initial_state(name, workflow_id), context=ctx)
    events = ctx.audit.list_events(workflow_id)
    return final, events, visited(events)


def make_service(tmp_path: Path, *, clock: Any = fixed_clock, **kwargs: Any) -> Any:
    """A WorkflowService on fresh SQLite files under ``tmp_path`` (fixed clock, fixture POs)."""
    from procurement_worker import db
    from procurement_worker.graph import make_checkpointer
    from procurement_worker.service import WorkflowService

    rules = kwargs.pop("rules", None) or load_rules(RULES_PATH)
    reviewers = kwargs.pop("reviewers", None) or load_reviewers(REVIEWERS_PATH, rules)
    settings = kwargs.pop("settings", None) or test_settings(
        worker_db_path=tmp_path / "worker.sqlite3",
        checkpoint_db_path=tmp_path / "checkpoints.sqlite3",
    )
    conn = db.connect(settings.worker_db_path)
    db.migrate(conn)
    po_repo = kwargs.pop("po_repo", None) or JsonFilePORepository(
        copy_pos(tmp_path), source_root=ROOT
    )
    return WorkflowService(
        settings,
        rules,
        reviewers,
        conn=conn,
        checkpointer=make_checkpointer(settings.checkpoint_db_path),
        po_repo=po_repo,
        clock=clock,
        **kwargs,
    )
