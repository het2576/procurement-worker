"""API endpoints that serve the web dashboard, and the dashboard's static hosting.

The dashboard (frontend/) is a separate client: these tests check only what the server gives it.
No network: FastAPI's TestClient calls the app in-process.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from procurement_worker.api import CSP, create_app, list_samples
from tests.conftest import INVOICES, ROOT
from tests.support import invoice_payload, make_service
from tests.support import test_settings as settings_for

FRONTEND = ROOT / "frontend"
REASON = "Checked with the requester and the warehouse; difference explained."


def service(tmp_path: Path, **settings: Any) -> Any:
    return make_service(
        tmp_path,
        settings=settings_for(
            worker_db_path=tmp_path / "worker.sqlite3",
            checkpoint_db_path=tmp_path / "checkpoints.sqlite3",
            sample_invoices_dir=INVOICES,
            **settings,
        ),
    )


@pytest.fixture
def svc(tmp_path: Path) -> Any:
    return service(tmp_path)


@pytest.fixture
def client(svc: Any) -> Generator[TestClient]:
    with TestClient(create_app(lambda: svc, frontend_dir=FRONTEND)) as c:
        yield c


def start(client: TestClient, name: int, intake_id: str | None = None) -> str:
    body = {"intake_id": intake_id or f"intake-{name}", "invoice": invoice_payload(name)}
    res = client.post(
        "/workflows/invoices",
        content=json.dumps(body, default=str),
        headers={"Content-Type": "application/json"},
    )
    assert res.status_code == 201, res.text
    return str(res.json()["workflow_id"])


# ---- GET /workflows -----------------------------------------------------------------------------


def test_list_workflows_returns_every_case(client: TestClient) -> None:
    review = start(client, 1024)
    matched = start(client, 1040)
    res = client.get("/workflows")
    assert res.status_code == 200
    listed = {w["workflow_id"]: w for w in res.json()["workflows"]}
    assert set(listed) == {review, matched}
    row = listed[review]
    assert row["status"] == "AWAITING_REVIEW"
    assert row["reconciliation_status"] == "DISCREPANCY"
    assert (row["invoice_id"], row["supplier_id"]) == ("INV-1024", "SUP-001")
    assert row["po_id"] == "PO-501"
    assert row["awaiting_since"] and row["escalated"] is False
    assert listed[matched]["status"] == "RECONCILED"


def test_list_workflows_filters_by_status_and_escalation(client: TestClient) -> None:
    review = start(client, 1024)
    start(client, 1040)
    waiting = client.get("/workflows", params={"status": "awaiting_review"}).json()["workflows"]
    assert [w["workflow_id"] for w in waiting] == [review]
    assert client.get("/workflows", params={"escalated": "true"}).json()["workflows"] == []
    assert len(client.get("/workflows", params={"escalated": "false"}).json()["workflows"]) == 2


@pytest.mark.parametrize(
    "params",
    [{"status": "NOT_A_STATUS"}, {"escalated": "maybe"}, {"limit": "5"}],
    ids=["unknown-status", "bad-flag", "unknown-param"],
)
def test_list_workflows_rejects_bad_queries(client: TestClient, params: dict[str, str]) -> None:
    res = client.get("/workflows", params=params)
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "SCHEMA"


# ---- GET /workflows/{id}/timeline ---------------------------------------------------------------


def test_timeline_has_rows_and_the_nine_audit_answers(client: TestClient) -> None:
    wid = start(client, 1024)
    cycle = client.get(f"/workflows/{wid}").json()["pending"]["review_cycle"]
    client.post(
        f"/workflows/{wid}/decision",
        json={"decision": "APPROVE", "reason": REASON, "review_cycle": cycle},
        headers={"X-Dev-Reviewer-Id": "dev.reviewer"},
    )
    res = client.get(f"/workflows/{wid}/timeline")
    assert res.status_code == 200
    data = res.json()
    events = [r["event"] for r in data["rows"]]
    assert "workflow_started" in events and "decision_applied" in events
    assert events.index("workflow_started") < events.index("decision_applied")
    assert set(data["rows"][0]) == {"time", "actor", "event", "node", "detail"}  # no payloads
    assert any(r["actor"] == "human:dev.reviewer" for r in data["rows"])
    assert len(data["answers"]) == 9
    assert all(a["question"] and isinstance(a["lines"], list) for a in data["answers"])


def test_timeline_of_unknown_workflow_is_404(client: TestClient) -> None:
    res = client.get("/workflows/wf-missing/timeline")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "WORKFLOW_NOT_FOUND"


# ---- /dev helpers -------------------------------------------------------------------------------


def test_dev_identities_lists_the_registry(client: TestClient) -> None:
    data = client.get("/dev/identities").json()
    assert data["auth_mode"] == "dev-only"
    reviewers = {r["id"]: r for r in data["reviewers"]}
    assert reviewers["dev.reviewer"]["role"] == "ap_reviewer"
    assert reviewers["dev.inactive"]["active"] is False
    assert [o["id"] for o in data["operators"]] == ["dev.operator"]
    assert data["reason_min_length"] == 10


def test_sample_invoices_are_listed_with_what_they_test(client: TestClient) -> None:
    samples = {s["name"]: s for s in client.get("/dev/sample-invoices").json()["invoices"]}
    assert len(samples) == len(list(INVOICES.glob("*.json")))
    s1024 = samples["invoice_1024"]
    assert s1024["invoice_id"] == "INV-1024" and s1024["total_amount"] == "50000.00"
    assert s1024["expected_status"] == "DISCREPANCY"
    assert s1024["expected_codes"] == ["QUANTITY_OVER"]
    assert samples["invoice_1040"]["expected_codes"] == []


def test_sample_invoice_content_keeps_decimals_as_text(client: TestClient) -> None:
    res = client.get("/dev/sample-invoices/invoice_1025")
    assert res.status_code == 200
    invoice = res.json()["invoice"]
    assert invoice["line_items"][0]["unit_price"] == "520.00"
    assert '"520.00"' in res.text and "520.0," not in res.text


@pytest.mark.parametrize("name", ["invoice_9999", "..%2Fconfig%2Frules", "..", "invoice_1024.json"])
def test_only_listed_samples_can_be_read(client: TestClient, name: str) -> None:
    res = client.get(f"/dev/sample-invoices/{name}")
    assert res.status_code == 404
    assert "rules" not in res.text.lower() or res.json()["error"]["code"] == "SAMPLE_NOT_FOUND"


def test_unreadable_files_are_not_offered(tmp_path: Path) -> None:
    folder = tmp_path / "invoices"
    folder.mkdir()
    (folder / "good.json").write_text('{"invoice_id": "INV-1", "total_amount": "1.00"}')
    (folder / "broken.json").write_text("{not json")
    (folder / "list.json").write_text("[1, 2]")
    (folder / "bad name.json").write_text("{}")
    assert [s["name"] for s in list_samples(folder)] == ["good"]
    assert list_samples(tmp_path / "missing") == []


# ---- static dashboard ---------------------------------------------------------------------------


def test_dashboard_is_served_with_strict_headers(client: TestClient) -> None:
    res = client.get("/")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/html")
    assert '<script type="module" src="src/main.js">' in res.text
    assert res.headers["Content-Security-Policy"] == CSP
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert res.headers["X-Auth-Mode"] == "dev-only"
    js = client.get("/src/main.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert client.get("/assets/fonts/archivo-latin.woff2").status_code == 200


def test_api_routes_take_precedence_over_static_files(client: TestClient) -> None:
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/workflows").json() == {"workflows": []}
    assert client.get("/nope.js").status_code == 404


def test_api_docs_are_exempt_from_the_dashboard_csp(client: TestClient) -> None:
    res = client.get("/docs")
    assert res.status_code == 200
    assert "Content-Security-Policy" not in res.headers


def test_without_a_frontend_only_the_api_is_served(svc: Any, tmp_path: Path) -> None:
    for folder in (None, tmp_path / "empty"):
        with TestClient(create_app(lambda: svc, frontend_dir=folder)) as c:
            assert c.get("/").status_code == 404
            assert c.get("/health").status_code == 200
