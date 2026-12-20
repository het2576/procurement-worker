"""T1.2: strict Pydantic domain models with safe normalisation."""

from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from procurement_worker.models import (
    CheckId,
    Discrepancy,
    Invoice,
    PurchaseOrder,
    ReconciliationResult,
    ReconciliationStatus,
    Severity,
    to_jsonable,
)

INVOICE_1024: dict[str, Any] = {
    "invoice_id": "INV-1024",
    "supplier_id": "SUP-001",
    "po_id": "PO-501",
    "currency": "INR",
    "invoice_date": "2026-12-18",
    "line_items": [
        {
            "line_id": "INV-L1",
            "item_id": "ITEM-100",
            "description": "Industrial components",
            "quantity": "100",
            "unit_price": "500.00",
            "line_total": "50000.00",
        }
    ],
    "subtotal": "50000.00",
    "tax_amount": "0.00",
    "total_amount": "50000.00",
}

PO_501: dict[str, Any] = {
    "po_id": "PO-501",
    "supplier_id": "SUP-001",
    "currency": "INR",
    "status": "OPEN",
    "version": 1,
    "line_items": [
        {
            "line_id": "PO-L1",
            "item_id": "ITEM-100",
            "description": "Industrial components",
            "quantity_ordered": "90",
            "unit_price": "500.00",
        }
    ],
}


def _inv(**changes: Any) -> dict[str, Any]:
    d = copy.deepcopy(INVOICE_1024)
    d.update(changes)
    return d


def _line(**changes: Any) -> dict[str, Any]:
    d = copy.deepcopy(INVOICE_1024)
    d["line_items"][0].update(changes)
    return d


def test_appendix_a_parses() -> None:
    inv = Invoice.model_validate(INVOICE_1024)
    po = PurchaseOrder.model_validate(PO_501)
    assert inv.line_items[0].quantity == Decimal("100")
    assert po.line_items[0].quantity_ordered == Decimal("90")
    assert po.version == 1
    assert po.tax_rate is None


def test_identifier_normalisation() -> None:
    inv = Invoice.model_validate(_inv(supplier_id=" sup-001 ", currency="inr", po_id="po-501"))
    assert inv.supplier_id == "SUP-001"
    assert inv.currency == "INR"
    assert inv.po_id == "PO-501"


def test_tax_rate_parses_string() -> None:
    po = PurchaseOrder.model_validate({**PO_501, "tax_rate": "0.18"})
    assert po.tax_rate == Decimal("0.18")
    with pytest.raises(ValidationError):
        PurchaseOrder.model_validate({**PO_501, "tax_rate": "1.5"})
    with pytest.raises(ValidationError):
        PurchaseOrder.model_validate({**PO_501, "tax_rate": 0.18})


@pytest.mark.parametrize(
    "payload",
    [
        _line(quantity=100.0),
        _line(quantity="0"),
        _line(unit_price="-1.00"),
        _line(quantity="NaN"),
        _line(quantity="1.1234567"),
        _inv(approved=True),
        _inv(line_items=[]),
        _inv(currency="RUPEE"),
        _inv(supplier_id=""),
        _inv(
            line_items=[INVOICE_1024["line_items"][0], dict(INVOICE_1024["line_items"][0])],
        ),
    ],
    ids=[
        "float-quantity",
        "zero-quantity",
        "negative-price",
        "nan",
        "too-many-places",
        "extra-field",
        "empty-lines",
        "bad-currency",
        "empty-id",
        "duplicate-line-id",
    ],
)
def test_rejected_payloads(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Invoice.model_validate(payload)


def test_duplicate_line_id_message_names_it() -> None:
    payload = _inv(line_items=[INVOICE_1024["line_items"][0]] * 2)
    with pytest.raises(ValidationError, match="INV-L1"):
        Invoice.model_validate(payload)


def test_missing_field_type_is_missing() -> None:
    payload = _inv()
    del payload["po_id"]
    with pytest.raises(ValidationError) as exc:
        Invoice.model_validate(payload)
    errors = exc.value.errors()
    assert [e["type"] for e in errors] == ["missing"]
    assert errors[0]["loc"] == ("po_id",)


def test_po_version_must_be_int() -> None:
    with pytest.raises(ValidationError):
        PurchaseOrder.model_validate({**PO_501, "version": "1"})
    with pytest.raises(ValidationError):
        PurchaseOrder.model_validate({**PO_501, "version": 0})


def test_models_are_frozen() -> None:
    inv = Invoice.model_validate(INVOICE_1024)
    with pytest.raises(ValidationError):
        inv.invoice_id = "X"  # type: ignore[misc]


def test_json_dump_keeps_decimal_strings() -> None:
    inv = Invoice.model_validate(INVOICE_1024)
    dumped = to_jsonable(inv)
    assert dumped["subtotal"] == "50000.00"
    assert dumped["line_items"][0]["unit_price"] == "500.00"
    assert dumped["invoice_date"] == "2026-12-18"


def _disc(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "discrepancy_id": "QUANTITY:INV-L1",
        "rule_id": "R-04",
        "check_id": "QUANTITY",
        "code": "QUANTITY_OVER",
        "scope": "INV-L1",
        "field": "line_items[INV-L1].quantity",
        "invoice_value": "100",
        "reference_value": "90",
        "difference": Decimal("10"),
        "amount_impact": Decimal("5000.00"),
        "severity": "HIGH",
        "message": "m",
        "evidence": [],
        "requires_human_review": True,
        "blocks_approval": False,
    }
    base.update(changes)
    return base


def test_discrepancy_id_must_match() -> None:
    d = Discrepancy.model_validate(_disc())
    assert d.check_id is CheckId.QUANTITY
    assert d.severity.rank == 3
    with pytest.raises(ValidationError, match="discrepancy_id"):
        Discrepancy.model_validate(_disc(discrepancy_id="QUANTITY:INV-L2"))


def test_reconciliation_result_review_flag() -> None:
    base: dict[str, Any] = {
        "invoice_id": "INV-1024",
        "po_id": "PO-501",
        "po_version": 1,
        "currency": "INR",
        "checks": [],
        "discrepancies": [],
        "summary": "s",
        "rules_version": "r",
    }
    ReconciliationResult.model_validate(
        {**base, "status": "MATCHED", "requires_human_review": False}
    )
    ReconciliationResult.model_validate(
        {**base, "status": "DISCREPANCY", "requires_human_review": True}
    )
    with pytest.raises(ValidationError):
        ReconciliationResult.model_validate(
            {**base, "status": "DISCREPANCY", "requires_human_review": False}
        )
    assert ReconciliationStatus("BLOCKED") is ReconciliationStatus.BLOCKED


def test_severity_rank_order() -> None:
    assert [s.rank for s in Severity] == [0, 1, 2, 3, 4]
