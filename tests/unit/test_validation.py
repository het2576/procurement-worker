"""T1.4: decimal-safe ingestion and invoice/PO validation."""

from __future__ import annotations

import copy
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from procurement_worker.config import RulesConfig
from procurement_worker.errors import MalformedPayloadError
from procurement_worker.ingestion import (
    canonical_json,
    load_json_file,
    load_json_text,
    payload_sha256,
)
from procurement_worker.models import ReconciliationStatus
from procurement_worker.validation import (
    json_pointer,
    missing_item_id_lines,
    parse_invoice,
    parse_purchase_order,
)
from tests.conftest import INVOICES, POS

TODAY = date(2026, 12, 19)


def _inv(name: str) -> dict[str, Any]:
    return load_json_file(INVOICES / f"invoice_{name}.json")


def test_valid_invoice(rules: RulesConfig) -> None:
    res = parse_invoice(_inv("1024"), rules, today=TODAY)
    assert res.status is None
    assert res.issues == []
    assert res.invoice is not None and res.invoice.invoice_id == "INV-1024"


def test_missing_po_id_is_incomplete(rules: RulesConfig) -> None:
    res = parse_invoice(_inv("1038"), rules, today=TODAY)
    assert res.status is ReconciliationStatus.INCOMPLETE_DATA
    assert res.invoice is None
    assert [(i.pointer, i.error_type) for i in res.issues] == [("/po_id", "missing")]
    assert "po_id" in res.issues[0].message
    assert res.issues[0].input_preview is None  # never echo the whole payload


def test_malformed_quantity_is_invalid(rules: RulesConfig) -> None:
    res = parse_invoice(_inv("1030"), rules, today=TODAY)
    assert res.status is ReconciliationStatus.INVALID_INPUT
    assert [i.pointer for i in res.issues] == ["/line_items/0/quantity"]
    assert "quantity" in res.issues[0].message
    assert res.issues[0].input_preview == "abc"


def test_missing_and_malformed_is_invalid(rules: RulesConfig) -> None:
    raw = _inv("1030")
    del raw["po_id"]
    res = parse_invoice(raw, rules, today=TODAY)
    assert res.status is ReconciliationStatus.INVALID_INPUT
    assert {i.error_type for i in res.issues} >= {"missing"}
    assert len(res.issues) == 2


def test_too_many_decimals_not_rounded(rules: RulesConfig) -> None:
    raw = _inv("1024")
    raw["subtotal"] = "50000.005"
    res = parse_invoice(raw, rules, today=TODAY)
    assert res.status is ReconciliationStatus.INVALID_INPUT
    assert [(i.pointer, i.error_type) for i in res.issues] == [("/subtotal", "too_many_decimals")]
    assert "50000.005" in res.issues[0].message


def test_unit_price_and_quantity_place_limits(rules: RulesConfig) -> None:
    raw = _inv("1024")
    raw["line_items"][0]["unit_price"] = "500.00001"  # 5 dp > 4
    raw["line_items"][0]["quantity"] = "100.0001"  # 4 dp > 3
    res = parse_invoice(raw, rules, today=TODAY)
    assert {i.pointer for i in res.issues} == {
        "/line_items/0/unit_price",
        "/line_items/0/quantity",
    }


def test_unsupported_currency(rules: RulesConfig) -> None:
    raw = _inv("1024")
    raw["currency"] = "XYZ"
    res = parse_invoice(raw, rules, today=TODAY)
    assert res.status is ReconciliationStatus.INVALID_INPUT
    assert res.issues[0].error_type == "unsupported_currency"


def test_future_date(rules: RulesConfig) -> None:
    raw = _inv("1024")
    raw["invoice_date"] = "2026-12-20"
    res = parse_invoice(raw, rules, today=TODAY)
    assert res.status is ReconciliationStatus.INVALID_INPUT
    assert res.issues[0].error_type == "future_date"


def test_raw_payload_not_mutated(rules: RulesConfig) -> None:
    raw = _inv("1024")
    raw["supplier_id"] = " sup-001 "
    before = copy.deepcopy(raw)
    parse_invoice(raw, rules, today=TODAY)
    assert raw == before


def test_canonical_json_stable() -> None:
    a = {"b": Decimal("500.00"), "a": [1, {"y": 2, "x": 1}]}
    b = {"a": [1, {"x": 1, "y": 2}], "b": Decimal("500.00")}
    assert canonical_json(a) == canonical_json(b)
    assert '"500.00"' in canonical_json(a)
    assert payload_sha256(a) == payload_sha256(b)


def test_load_json_text_uses_decimal() -> None:
    data = load_json_text('{"a": 500.10}')
    assert isinstance(data["a"], Decimal)
    assert data["a"] == Decimal("500.10")
    assert str(data["a"]) == "500.10"


@pytest.mark.parametrize("text", ["[1, 2]", '"x"', "{not json", '{"a": NaN}', '{"a": Infinity}'])
def test_load_json_text_rejects(text: str) -> None:
    with pytest.raises(MalformedPayloadError):
        load_json_text(text)


def test_invalid_po_missing_supplier(rules: RulesConfig) -> None:
    res = parse_purchase_order(load_json_file(POS / "po_506.json"), rules)
    assert res.purchase_order is None
    assert ("/supplier_id", "missing") in [(i.pointer, i.error_type) for i in res.issues]
    assert all(i.source == "purchase_order" for i in res.issues)


def test_valid_po(rules: RulesConfig) -> None:
    res = parse_purchase_order(load_json_file(POS / "po_502.json"), rules)
    assert res.purchase_order is not None
    assert res.purchase_order.tax_rate == Decimal("0.18")


def test_missing_item_id_lines(rules: RulesConfig) -> None:
    res = parse_invoice(_inv("1029"), rules, today=TODAY)
    assert res.invoice is not None
    assert missing_item_id_lines(res.invoice) == ["INV-L1"]


def test_json_pointer_escaping() -> None:
    assert json_pointer(("line_items", 0, "quantity")) == "/line_items/0/quantity"
    assert json_pointer(("a/b", "c~d")) == "/a~1b/c~0d"
