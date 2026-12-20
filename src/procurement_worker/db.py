"""SQLite connection, PRAGMAs, migrations, transactions (PRD §28).

Money and quantities are stored as TEXT (``str(Decimal)``), never REAL. Timestamps are
ISO-8601 UTC strings with microseconds, so they also sort lexicographically.
``audit_events`` and ``decisions`` are append-only, enforced by triggers.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path

from procurement_worker.errors import TransientRepositoryError

SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS intakes (
    intake_id       TEXT PRIMARY KEY,
    workflow_id     TEXT NOT NULL UNIQUE,
    payload_sha256  TEXT NOT NULL,
    raw_payload     TEXT NOT NULL,
    correlation_id  TEXT NOT NULL,
    received_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflows (
    workflow_id            TEXT PRIMARY KEY,
    intake_id              TEXT NOT NULL UNIQUE REFERENCES intakes(intake_id),
    status                 TEXT NOT NULL,
    reconciliation_status  TEXT,
    supplier_id            TEXT,
    invoice_id             TEXT,
    po_id                  TEXT,
    awaiting_since         TEXT,
    escalated              INTEGER NOT NULL DEFAULT 0 CHECK (escalated IN (0, 1)),
    last_error             TEXT,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_workflows_status ON workflows(status, updated_at);
CREATE INDEX IF NOT EXISTS ix_workflows_invoice ON workflows(supplier_id, invoice_id);

CREATE TABLE IF NOT EXISTS audit_events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id        TEXT NOT NULL UNIQUE,
    dedupe_key      TEXT UNIQUE,
    workflow_id     TEXT NOT NULL,
    event_type      TEXT NOT NULL,
    actor           TEXT NOT NULL,
    correlation_id  TEXT NOT NULL,
    timestamp       TEXT NOT NULL,
    payload         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_workflow ON audit_events(workflow_id, seq);

CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_events_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;

CREATE TABLE IF NOT EXISTS decisions (
    decision_id   TEXT PRIMARY KEY,
    workflow_id   TEXT NOT NULL REFERENCES workflows(workflow_id),
    review_cycle  INTEGER NOT NULL CHECK (review_cycle >= 1),
    reviewer_id   TEXT NOT NULL,
    decision      TEXT NOT NULL
                  CHECK (decision IN ('APPROVE', 'REJECT', 'REQUEST_INFORMATION', 'CORRECT_DATA')),
    reason        TEXT NOT NULL,
    corrections   TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL,
    UNIQUE (workflow_id, review_cycle)
);
CREATE TRIGGER IF NOT EXISTS decisions_no_update BEFORE UPDATE ON decisions
BEGIN SELECT RAISE(ABORT, 'decisions is append-only'); END;
CREATE TRIGGER IF NOT EXISTS decisions_no_delete BEFORE DELETE ON decisions
BEGIN SELECT RAISE(ABORT, 'decisions is append-only'); END;

CREATE TABLE IF NOT EXISTS actions (
    action_id        TEXT PRIMARY KEY,
    idempotency_key  TEXT NOT NULL UNIQUE,
    workflow_id      TEXT NOT NULL REFERENCES workflows(workflow_id),
    action_type      TEXT NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('PENDING', 'SUCCEEDED', 'FAILED', 'UNKNOWN')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    request_payload  TEXT NOT NULL,
    result_payload   TEXT,
    last_error       TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS simulated_ap_ledger (
    external_ref     TEXT PRIMARY KEY,
    idempotency_key  TEXT NOT NULL UNIQUE,
    invoice_id       TEXT NOT NULL,
    supplier_id      TEXT NOT NULL,
    amount           TEXT NOT NULL,
    currency         TEXT NOT NULL,
    accepted_at      TEXT NOT NULL
);
"""


def iso(dt: datetime) -> str:
    """ISO-8601 UTC with microseconds (sortable as text)."""
    if dt.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def from_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _is_transient(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message


@contextmanager
def translate_errors() -> Generator[None]:
    """Re-raise SQLite "locked"/"busy" errors as ``TransientRepositoryError``."""
    try:
        yield
    except sqlite3.OperationalError as exc:
        if _is_transient(exc):
            raise TransientRepositoryError(f"SQLite busy: {exc}") from exc
        raise


def transient_safe[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Decorator form of ``translate_errors``."""

    @wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with translate_errors():
            return fn(*args, **kwargs)

    return wrapper


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the worker database with the §28 connection settings."""
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    with translate_errors():
        conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Apply the schema idempotently and set ``PRAGMA user_version``."""
    with translate_errors():
        conn.executescript(SCHEMA_SQL)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def user_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0])


@contextmanager
def transaction(conn: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` … ``COMMIT`` / ``ROLLBACK``. Nested use joins the outer transaction."""
    if conn.in_transaction:
        yield conn
        return
    with translate_errors():
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        with translate_errors():
            conn.execute("COMMIT")
