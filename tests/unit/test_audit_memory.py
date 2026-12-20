"""T2.1: in-memory audit log contract and payload safety."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from procurement_worker.audit import AuditEventType, InMemoryAuditLog, safe_payload
from procurement_worker.models import Severity

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)


def _log() -> InMemoryAuditLog:
    return InMemoryAuditLog(lambda: NOW)


def _record(log: InMemoryAuditLog, **kw: object) -> str:
    args: dict[str, object] = {
        "workflow_id": "wf-1",
        "event_type": AuditEventType.WORKFLOW_STARTED,
        "actor": "system:digital-worker",
        "payload": {},
        "correlation_id": "c-1",
    }
    args.update(kw)
    return log.record(**args)  # type: ignore[arg-type]


def test_dedupe_returns_same_id_and_adds_nothing() -> None:
    log = _log()
    first = _record(log, dedupe_key="k1")
    second = _record(log, dedupe_key="k1", payload={"different": True})
    assert first == second
    assert len(log.list_events("wf-1")) == 1


def test_no_dedupe_key_always_appends() -> None:
    log = _log()
    _record(log)
    _record(log)
    assert len(log.list_events("wf-1")) == 2


def test_order_and_workflow_filter() -> None:
    log = _log()
    _record(log, event_type=AuditEventType.WORKFLOW_STARTED)
    _record(log, workflow_id="wf-2")
    _record(log, event_type=AuditEventType.WORKFLOW_COMPLETED)
    types = [e.event_type for e in log.list_events("wf-1")]
    assert types == [AuditEventType.WORKFLOW_STARTED, AuditEventType.WORKFLOW_COMPLETED]


def test_no_update_or_delete_api() -> None:
    log = _log()
    for name in ("update", "delete", "remove", "clear"):
        assert not hasattr(log, name)


def test_safe_payload() -> None:
    out = safe_payload(
        {
            "amount": Decimal("5000.00"),
            "api_key": "sk-123",
            "nested": {"Authorization": "Bearer x", "ok": 1, "llm_api_token": "t"},
            "when": NOW,
            "day": date(2026, 12, 18),
            "sev": Severity.HIGH,
            "long": "x" * 600,
            "items": (Decimal("1"), "a"),
        }
    )
    assert out["amount"] == "5000.00"
    assert "api_key" not in out
    assert out["nested"] == {"ok": 1}
    assert out["when"] == "2026-12-19T10:00:00+00:00"
    assert out["day"] == "2026-12-18"
    assert out["sev"] == "HIGH"
    assert len(out["long"]) == 500
    assert out["items"] == ["1", "a"]
