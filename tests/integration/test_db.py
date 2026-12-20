"""T3.1: SQLite schema, migrations, append-only triggers and repositories."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from procurement_worker import db
from procurement_worker.audit import AuditEventType, SqliteAuditLog
from procurement_worker.errors import DecisionConflictError, TransientRepositoryError
from procurement_worker.models import ApprovalChoice, ApprovalDecision, WorkflowStatus
from procurement_worker.repository import (
    DecisionRepository,
    IntakeRepository,
    WorkflowRepository,
)

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "worker.sqlite3")
    db.migrate(c)
    return c


def _wf(conn: sqlite3.Connection, wid: str = "wf-1", intake: str = "in-1") -> WorkflowRepository:
    IntakeRepository(conn).insert_or_get(intake, wid, "h", "{}", "c", NOW)
    repo = WorkflowRepository(conn, lambda: NOW)
    repo.create(wid, intake)
    return repo


def _decision(cycle: int = 1, did: str = "d-1") -> ApprovalDecision:
    return ApprovalDecision(
        decision_id=did,
        workflow_id="wf-1",
        review_cycle=cycle,
        reviewer_id="dev.reviewer",
        decision=ApprovalChoice.REJECT,
        reason="Not authorised by the requester.",
        corrections=[],
        created_at=NOW,
    )


def test_migrate_is_idempotent(conn: sqlite3.Connection) -> None:
    db.migrate(conn)
    assert db.user_version(conn) == 1
    pragmas = {
        "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
        "foreign_keys": conn.execute("PRAGMA foreign_keys").fetchone()[0],
        "busy_timeout": conn.execute("PRAGMA busy_timeout").fetchone()[0],
    }
    assert pragmas == {"journal_mode": "wal", "foreign_keys": 1, "busy_timeout": 5000}


def test_audit_events_append_only(conn: sqlite3.Connection) -> None:
    SqliteAuditLog(conn, lambda: NOW).record(
        workflow_id="wf-1",
        event_type=AuditEventType.WORKFLOW_STARTED,
        actor="system:digital-worker",
        payload={},
        correlation_id="c",
    )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE audit_events SET actor = 'x'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM audit_events")


def test_decisions_append_only_and_unique_per_cycle(conn: sqlite3.Connection) -> None:
    _wf(conn)
    repo = DecisionRepository(conn)
    repo.append(_decision())
    with pytest.raises(DecisionConflictError):
        repo.append(_decision(did="d-2"))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE decisions SET reason = 'changed'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM decisions")
    got = repo.get("d-1")
    assert got is not None and got.reason == "Not authorised by the requester."
    assert got.created_at == NOW
    assert [d.decision_id for d in repo.list_for_workflow("wf-1")] == ["d-1"]
    for name in ("update", "delete"):
        assert not hasattr(repo, name)


def test_compare_and_set_status(conn: sqlite3.Connection) -> None:
    repo = _wf(conn)
    exp, new = WorkflowStatus.RECEIVED, WorkflowStatus.IN_PROGRESS
    assert repo.compare_and_set_status("wf-1", exp, new) is True
    assert repo.compare_and_set_status("wf-1", exp, new) is False
    rec = repo.get("wf-1")
    assert rec is not None and rec.status is WorkflowStatus.IN_PROGRESS


def test_set_status_records_transition_and_awaiting_since(conn: sqlite3.Connection) -> None:
    repo = _wf(conn)
    audit = SqliteAuditLog(conn, lambda: NOW)
    for _ in range(2):  # the second call is a no-op
        repo.set_status(
            "wf-1",
            WorkflowStatus.AWAITING_REVIEW,
            reason="review",
            audit=audit,
            correlation_id="c",
            dedupe_key="k1",
        )
    rec = repo.get("wf-1")
    assert rec is not None and rec.awaiting_since is not None
    transitions = [
        e.payload
        for e in audit.list_events("wf-1")
        if e.event_type is AuditEventType.STATE_TRANSITION
    ]
    assert transitions == [{"from": "RECEIVED", "to": "AWAITING_REVIEW", "reason": "review"}]


def test_insert_or_get(conn: sqlite3.Connection) -> None:
    repo = IntakeRepository(conn)
    first, created = repo.insert_or_get("in-1", "wf-1", "h1", '{"a":"1"}', "c", NOW)
    second, created2 = repo.insert_or_get("in-1", "wf-other", "h2", "{}", "c2", NOW)
    assert created is True and created2 is False
    assert second == first
    assert second.payload_sha256 == "h1"


def test_decimal_text_round_trip(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO simulated_ap_ledger VALUES ('AP-1', 'k', 'INV', 'SUP', ?, 'INR', 't')",
        ("500.00",),
    )
    amount = conn.execute("SELECT amount FROM simulated_ap_ledger").fetchone()[0]
    assert amount == "500.00"


def test_find_other_workflows_for_invoice(conn: sqlite3.Connection) -> None:
    repo = _wf(conn, "wf-1", "in-1")
    _wf(conn, "wf-2", "in-2")
    _wf(conn, "wf-3", "in-3")
    for wid in ("wf-1", "wf-2", "wf-3"):
        repo.update_case_fields(wid, supplier_id="SUP-001", invoice_id="INV-1040")
    audit = SqliteAuditLog(conn, lambda: NOW)
    repo.set_status(
        "wf-3",
        WorkflowStatus.INVALID,
        reason="x",
        audit=audit,
        correlation_id="c",
        dedupe_key=None,
    )
    assert repo.find_other_workflows_for_invoice("SUP-001", "INV-1040", "wf-1") == ["wf-2"]


def test_find_by_status_older_than(conn: sqlite3.Connection) -> None:
    repo = _wf(conn)
    assert [r.workflow_id for r in repo.find_by_status([WorkflowStatus.RECEIVED])] == ["wf-1"]
    assert repo.find_by_status([WorkflowStatus.RECEIVED], older_than=NOW) == []
    assert len(repo.find_by_status([WorkflowStatus.RECEIVED], NOW + timedelta(minutes=1))) == 1


def test_locked_database_is_transient(tmp_path: Path) -> None:
    path = tmp_path / "locked.sqlite3"
    a = db.connect(path)
    db.migrate(a)
    b = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=0.05)
    b.execute("PRAGMA busy_timeout=50")
    a.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(TransientRepositoryError), db.translate_errors():
            b.execute("BEGIN IMMEDIATE")
    finally:
        a.execute("ROLLBACK")
