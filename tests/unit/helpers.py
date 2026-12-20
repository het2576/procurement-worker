"""Small helpers for loading validated fixtures in unit tests."""

from __future__ import annotations

from datetime import date

from procurement_worker.config import RulesConfig
from procurement_worker.ingestion import load_json_file
from procurement_worker.models import Invoice, PurchaseOrder
from procurement_worker.validation import parse_invoice, parse_purchase_order
from tests.conftest import INVOICES, POS

TODAY = date(2026, 12, 19)


def invoice(n: str | int, rules: RulesConfig) -> Invoice:
    res = parse_invoice(load_json_file(INVOICES / f"invoice_{n}.json"), rules, today=TODAY)
    assert res.invoice is not None, res.issues
    return res.invoice


def po(n: str | int, rules: RulesConfig) -> PurchaseOrder:
    res = parse_purchase_order(load_json_file(POS / f"po_{n}.json"), rules)
    assert res.purchase_order is not None, res.issues
    return res.purchase_order
