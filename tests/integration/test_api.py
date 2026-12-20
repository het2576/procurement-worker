"""T6.1: FastAPI endpoints (PRD §13, §30.5). Dev-only identity headers; no network."""

from __future__ import annotations

import json
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from procurement_worker.api import MAX_BODY_BYTES, create_app
from procurement_worker.execution import FaultMode
from procurement_worker.repository import FlakyPORepository, JsonFilePORepository
from tests.conftest import INVOICES, ROOT
from tests.support import copy_pos, invoice_payload, make_service
from tests.support import test_settings as settings_for

REASON = "Checked with the requester and the warehouse; difference explained."


@pytest.fixture
def svc(tmp_path: Path) -> Any:
    return make_service(tmp_path)


@pytest.fixture
def client(svc: Any) -> Generator[TestClient]:
    with TestClient(create_app(lambda: svc)) as c:
        yield c


def post_invoice(client: TestClient, name: int, intake_id: str | None = None) -> Any:
    body = {"intake_id": intake_id or f"intake-{name}", "invoice": invoice_payload(name)}
    return client.post(
        "/workflows/invoices",
        content=json.dumps(body, default=str),
        headers={"Content-Type": "application/json"},
    )


def decision(
    client: TestClient, wid: str, choice: str, reviewer: str | None = "dev.reviewer", **body: Any
) -> Any:
    cycle = client.get(f"/workflows/{wid}").json()["pending"]
    payload = {
        "decision": choice,
        "reason": REASON,
        "review_cycle": cycle["review_cycle"] if cycle else 1,
    }
    payload.update(body)
    headers = {"X-Dev-Reviewer-Id": reviewer} if reviewer else {}
    return client.post(f"/workflows/{wid}/decision", json=payload, headers=headers)


def rows(svc: Any, table: str) -> int:
    return int(svc.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


# ---- the happy path ------------------------------------------------------------------------------


def test_discrepancy_review_and_approval_flow(client: TestClient, svc: Any) -> None:
    res = post_invoice(client, 1024)
    assert res.status_code == 201
    started = res.json()
    assert started["status"] == "AWAITING_REVIEW" and started["created"] is True
    wid = started["workflow_id"]
    assert res.headers["X-Auth-Mode"] == "dev-only"

    view = client.get(f"/workflows/{wid}").json()
    assert view["status"] == "AWAITING_REVIEW"
    assert view["pending"]["type"] == "REVIEW_REQUIRED"
    [d] = view["reconciliation_result"]["discrepancies"]
    assert d["code"] == "QUANTITY_OVER"
    assert d["difference"] == "10" and d["amount_impact"] == "5000.00"  # strings, never floats
    assert view["investigation"]["label"] == "AI-generated suggestion — not verified" or (
        view["investigation"]["status"] == "DISABLED"
    )
    assert view["escalated"] is False and view["created_at"]

    res = decision(client, wid, "APPROVE")
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "ACCEPTED"
    events = client.get(f"/workflows/{wid}/events").json()["events"]
    types = [e["event_type"] for e in events]
    assert "decision_applied" in types and "action_succeeded" in types
    approved = next(e for e in events if e["event_type"] == "decision_submitted")
    assert approved["actor"] == "human:dev.reviewer"
    assert rows(svc, "simulated_ap_ledger") == 1


def test_matched_invoice_needs_no_review(client: TestClient) -> None:
    res = post_invoice(client, 1040)
    assert res.status_code == 201 and res.json()["status"] == "RECONCILED"


def test_health_and_auth_mode_header(client: TestClient) -> None:
    res = client.get("/health")
    assert res.json() == {"status": "ok", "auth_mode": "dev-only"}
    assert res.headers["X-Auth-Mode"] == "dev-only"
    assert client.get("/workflows/wf-missing").headers["X-Auth-Mode"] == "dev-only"


# ---- intake ------------------------------------------------------------------------------------


def test_duplicate_intake_and_conflict(client: TestClient, svc: Any) -> None:
    first = post_invoice(client, 1040)
    again = post_invoice(client, 1040)
    assert first.status_code == 201
    assert again.status_code == 200 and again.json()["created"] is False
    assert again.json()["workflow_id"] == first.json()["workflow_id"]
    conflict = client.post(
        "/workflows/invoices",
        content=json.dumps({"intake_id": "intake-1040", "invoice": invoice_payload(1024)}),
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "INTAKE_CONFLICT"
    assert rows(svc, "workflows") == 1


def test_json_numbers_are_kept_as_decimal_text(client: TestClient, svc: Any) -> None:
    raw = (INVOICES / "invoice_1001.json").read_text(encoding="utf-8")
    payload = json.loads(raw)
    unit_price = payload["line_items"][0]["unit_price"]
    text = json.dumps({"intake_id": "intake-num", "invoice": payload})
    # Replace the quoted unit price with a bare JSON number that has a trailing zero.
    text = text.replace(f'"unit_price": "{unit_price}"', '"unit_price": 500.10', 1)
    assert '"unit_price": 500.10' in text
    res = client.post("/workflows/invoices", content=text)
    assert res.status_code == 201, res.text
    stored = svc.conn.execute(
        "SELECT raw_payload FROM intakes WHERE intake_id = 'intake-num'"
    ).fetchone()[0]
    unit = json.loads(stored)["line_items"][0]["unit_price"]
    assert unit == "500.10"  # stored as decimal text with its trailing zero, never a float
    assert '"unit_price":"500.10"' in stored


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        (b"{not json", 400, "MALFORMED_PAYLOAD"),
        (b"[1, 2]", 400, "MALFORMED_PAYLOAD"),
        (b"", 400, "MALFORMED_PAYLOAD"),
        (b'{"intake_id": "x"}', 422, "SCHEMA"),
        (b'{"intake_id": "x", "invoice": {}, "extra": 1}', 422, "SCHEMA"),
        (b'{"intake_id": 7, "invoice": {}}', 422, "SCHEMA"),
    ],
)
def test_bad_intake_bodies(client: TestClient, body: bytes, status: int, code: str) -> None:
    res = client.post("/workflows/invoices", content=body)
    assert res.status_code == status, res.text
    assert res.json()["error"]["code"] == code


def test_oversized_body_is_rejected(client: TestClient, svc: Any) -> None:
    big = json.dumps({"intake_id": "big", "invoice": {"pad": "x" * MAX_BODY_BYTES}})
    res = client.post("/workflows/invoices", content=big)
    assert res.status_code == 413
    assert rows(svc, "intakes") == 0


def test_unknown_workflow_is_404(client: TestClient) -> None:
    assert client.get("/workflows/wf-nope").status_code == 404
    assert client.get("/workflows/wf-nope/events").status_code == 404
    res = client.post(
        "/workflows/wf-nope/decision",
        json={"decision": "REJECT", "reason": REASON, "review_cycle": 1},
        headers={"X-Dev-Reviewer-Id": "dev.reviewer"},
    )
    assert res.status_code == 404


# ---- decisions (§30.5 status codes) ------------------------------------------------------------


def test_decision_without_identity_header_is_401(client: TestClient) -> None:
    wid = post_invoice(client, 1024).json()["workflow_id"]
    res = decision(client, wid, "APPROVE", reviewer=None)
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "IDENTITY_REQUIRED"


def test_reviewer_id_in_body_is_refused(client: TestClient) -> None:
    wid = post_invoice(client, 1024).json()["workflow_id"]
    res = decision(client, wid, "APPROVE", reviewer_id="dev.supervisor")
    assert res.status_code == 422


def test_decision_refusals_map_to_status_codes(client: TestClient, svc: Any) -> None:
    blocked = post_invoice(client, 1026).json()["workflow_id"]
    res = decision(client, blocked, "APPROVE")
    assert (res.status_code, res.json()["error"]["code"]) == (403, "NOT_ALLOWED")

    wid = post_invoice(client, 1024).json()["workflow_id"]
    stale = decision(client, wid, "APPROVE", review_cycle=99)
    assert (stale.status_code, stale.json()["error"]["code"]) == (409, "STALE_CYCLE")
    unknown = decision(client, wid, "APPROVE", reviewer="mallory")
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (403, "UNKNOWN_REVIEWER")
    system = decision(client, wid, "APPROVE", reviewer="system:digital-worker")
    assert (system.status_code, system.json()["error"]["code"]) == (403, "IMPERSONATION")
    short = decision(client, wid, "APPROVE", reason="ok")
    assert (short.status_code, short.json()["error"]["code"]) == (422, "REASON_REQUIRED")
    bad = decision(client, wid, "MAYBE")
    assert (bad.status_code, bad.json()["error"]["code"]) == (422, "SCHEMA")
    assert rows(svc, "simulated_ap_ledger") == 0

    assert decision(client, wid, "REJECT").status_code == 200
    late = decision(client, wid, "APPROVE")
    assert (late.status_code, late.json()["error"]["code"]) == (409, "NOT_AWAITING")
    assert rows(svc, "simulated_ap_ledger") == 0


# ---- resume ------------------------------------------------------------------------------------


def test_resume_on_awaiting_review_is_409_with_next_step(client: TestClient, svc: Any) -> None:
    wid = post_invoice(client, 1024).json()["workflow_id"]
    res = client.post(f"/workflows/{wid}/resume", headers={"X-Dev-Actor-Id": "dev.operator"})
    assert res.status_code == 409
    err = res.json()["error"]
    assert err["code"] == "NOT_RESUMABLE" and err["status"] == "AWAITING_REVIEW"
    assert "decision" in err["next_step"]
    assert rows(svc, "actions") == 0  # resume can never execute an action


def test_resume_requires_identity(client: TestClient) -> None:
    wid = post_invoice(client, 1024).json()["workflow_id"]
    assert client.post(f"/workflows/{wid}/resume").status_code == 401


def test_resume_provides_requested_information(client: TestClient) -> None:
    wid = post_invoice(client, 1024).json()["workflow_id"]
    assert decision(client, wid, "REQUEST_INFORMATION").json()["status"] == "AWAITING_INFORMATION"
    missing = client.post(f"/workflows/{wid}/resume", headers={"X-Dev-Actor-Id": "dev.reviewer"})
    assert missing.status_code == 422
    res = client.post(
        f"/workflows/{wid}/resume",
        json={"note": "Warehouse confirmed 100 units were delivered."},
        headers={"X-Dev-Actor-Id": "dev.reviewer"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "AWAITING_REVIEW"


def test_resume_reconciles_an_unknown_action(client: TestClient, svc: Any) -> None:
    svc.ap.set_fault(FaultMode.TIMEOUT_AFTER_COMMIT, first_calls=1)
    wid = post_invoice(client, 1024).json()["workflow_id"]
    assert decision(client, wid, "APPROVE").json()["status"] == "ACTION_UNKNOWN"
    reviewer = client.post(f"/workflows/{wid}/resume", headers={"X-Dev-Actor-Id": "dev.reviewer"})
    assert (reviewer.status_code, reviewer.json()["error"]["code"]) == (403, "NOT_OPERATOR")
    res = client.post(f"/workflows/{wid}/resume", headers={"X-Dev-Actor-Id": "dev.operator"})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "ACCEPTED"
    assert rows(svc, "simulated_ap_ledger") == 1 and svc.ap.calls == 1


def test_stalled_start_then_resume_recovers(tmp_path: Path) -> None:
    repo = FlakyPORepository(JsonFilePORepository(copy_pos(tmp_path), source_root=ROOT), 10)
    service = make_service(tmp_path, po_repo=repo)
    with TestClient(create_app(lambda: service)) as client:
        res = post_invoice(client, 1024)
        assert res.status_code == 503
        err = res.json()["error"]
        assert err["code"] == "WORKFLOW_STALLED" and err["status"] == "STALLED"
        repo.failures = 0
        resumed = client.post(
            f"/workflows/{err['workflow_id']}/resume", headers={"X-Dev-Actor-Id": "dev.operator"}
        )
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["status"] == "AWAITING_REVIEW"


# ---- startup ----------------------------------------------------------------------------------


def test_startup_is_refused_in_production(tmp_path: Path) -> None:
    settings = settings_for(
        env="production",
        worker_db_path=tmp_path / "worker.sqlite3",
        checkpoint_db_path=tmp_path / "checkpoints.sqlite3",
    )
    service = make_service(tmp_path, settings=settings)
    with (
        pytest.raises(RuntimeError, match="PW_ENV=production"),
        TestClient(create_app(lambda: service)),
    ):
        pass


def test_startup_logs_a_dev_only_warning(svc: Any, caplog: pytest.LogCaptureFixture) -> None:
    with (
        caplog.at_level("WARNING", logger="procurement_worker.api"),
        TestClient(create_app(lambda: svc)),
    ):
        pass
    assert any("DEV-ONLY" in r.getMessage() for r in caplog.records)
