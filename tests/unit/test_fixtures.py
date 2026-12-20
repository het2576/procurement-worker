"""T1.3: synthetic fixtures are loadable, valid where intended and arithmetically consistent."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from procurement_worker.models import Invoice, PurchaseOrder
from tests.conftest import DATA, INVOICES, POS

INVALID_INVOICES = {"invoice_1030.json", "invoice_1038.json"}
INVALID_POS = {"po_506.json"}
WRONG_LINE_TOTAL = {"invoice_1031.json"}


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)


INVOICE_FILES = sorted(INVOICES.glob("*.json"))
PO_FILES = sorted(POS.glob("*.json"))


def test_fixture_counts() -> None:
    assert len(INVOICE_FILES) == 18
    assert len(PO_FILES) == 6


@pytest.mark.parametrize("path", INVOICE_FILES + PO_FILES, ids=lambda p: p.name)
def test_loads_and_uses_strings_for_money(path: Path) -> None:
    data = _load(path)
    assert isinstance(data, dict)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        else:
            assert not isinstance(node, Decimal), f"{path.name}: JSON number found: {node}"

    walk(data)


@pytest.mark.parametrize(
    "path", [p for p in INVOICE_FILES if p.name not in INVALID_INVOICES], ids=lambda p: p.name
)
def test_valid_invoices_validate_and_add_up(path: Path) -> None:
    inv = Invoice.model_validate(_load(path))
    if path.name not in WRONG_LINE_TOTAL:
        for line in inv.line_items:
            assert line.line_total == line.quantity * line.unit_price
    assert inv.subtotal == sum((li.line_total for li in inv.line_items), Decimal("0"))
    assert inv.total_amount == inv.subtotal + inv.tax_amount


@pytest.mark.parametrize("name", sorted(INVALID_INVOICES))
def test_invalid_invoices_fail(name: str) -> None:
    with pytest.raises(ValidationError):
        Invoice.model_validate(_load(INVOICES / name))


@pytest.mark.parametrize("path", PO_FILES, ids=lambda p: p.name)
def test_pos_validate_except_invalid(path: Path) -> None:
    if path.name in INVALID_POS:
        with pytest.raises(ValidationError):
            PurchaseOrder.model_validate(_load(path))
    else:
        PurchaseOrder.model_validate(_load(path))


def test_expectations_cover_every_fixture() -> None:
    expectations = json.loads((DATA / "fixture_expectations.json").read_text(encoding="utf-8"))
    assert set(expectations) == {p.name for p in INVOICE_FILES}
    referenced_pos = {e["po"] for e in expectations.values() if e["po"]}
    assert referenced_pos == {p.name for p in PO_FILES}


def test_deliberate_defects_kept() -> None:
    assert _load(INVOICES / "invoice_1030.json")["line_items"][0]["quantity"] == "abc"
    assert "po_id" not in _load(INVOICES / "invoice_1038.json")
    assert _load(INVOICES / "invoice_1029.json")["line_items"][0]["item_id"] is None
    assert "supplier_id" not in _load(POS / "po_506.json")
    assert _load(INVOICES / "invoice_1031.json")["line_items"][0]["line_total"] == "45500.00"
