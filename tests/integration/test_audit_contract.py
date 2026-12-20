"""T3.2: the same contract for InMemoryAuditLog and SqliteAuditLog."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from procurement_worker import db
from procurement_worker.audit import (
    AuditEventType,
    AuditLog,
    InMemoryAuditLog,
    SqliteAuditLog,
)

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)


def _memory(_: Path) -> AuditLog:
    return InMemoryAuditLog(lambda: NOW)


def _sqlite(tmp_path: Path) -> AuditLog:
    conn = db.connect(tmp_path / "worker.sqlite3")
    db.migrate(conn)
    return SqliteAuditLog(conn, lambda: NOW)


@pytest.fixture(params=[_memory, _sqlite], ids=["memory", "sqlite"])
def log(request: pytest.FixtureRequest, tmp_path: Path) -> AuditLog:
    factory: Callable[[Path], AuditLog] = request.param
    return factory(tmp_path)


def _rec(log: AuditLog, **kw: Any) -> str:
    args: dict[str, Any] = {
        "workflow_id": "wf-1",
        "event_type": AuditEventType.NODE_STARTED,
        "actor": "system:digital-worker",
        "payload": {"node": "x"},
        "correlation_id": "c",
    }
    args.update(kw)
    return log.record(**args)


def test_dedupe(log: AuditLog) -> None:
    a = _rec(log, dedupe_key="k")
    b = _rec(log, dedupe_key="k", payload={"node": "other"})
    assert a == b
    events = log.list_events("wf-1")
    assert len(events) == 1
    assert events[0].payload == {"node": "x"}


def test_order(log: AuditLog) -> None:
    ids = [_rec(log, payload={"i": i}) for i in range(5)]
    assert [e.event_id for e in log.list_events("wf-1")] == ids
    assert log.list_events("wf-other") == []


def test_payload_safety(log: AuditLog) -> None:
    _rec(log, payload={"amount": Decimal("1.50"), "api_key": "secret", "s": "x" * 900})
    payload = log.list_events("wf-1")[0].payload
    assert payload["amount"] == "1.50"
    assert "api_key" not in payload
    assert len(payload["s"]) == 500


def test_no_mutation_api(log: AuditLog) -> None:
    for name in ("update", "delete", "remove", "clear"):
        assert not hasattr(log, name)


def test_event_fields(log: AuditLog) -> None:
    _rec(log, actor="human:dev.reviewer", correlation_id="corr-9", dedupe_key="dk")
    e = log.list_events("wf-1")[0]
    assert (e.actor, e.correlation_id, e.dedupe_key) == ("human:dev.reviewer", "corr-9", "dk")
    assert e.timestamp == NOW
