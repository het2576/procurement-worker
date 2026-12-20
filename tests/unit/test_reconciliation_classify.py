"""T1.7: classification precedence, summaries and result builders."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from procurement_worker.config import RulesConfig
from procurement_worker.ingestion import load_json_file
from procurement_worker.models import (
    CheckId,
    ComparisonOutcome,
    DiscrepancyCode,
    ReconciliationStatus,
)
from procurement_worker.reconciliation import (
    classify,
    compare,
    make_discrepancy,
    reconcile,
    result_for_incomplete_invoice,
    result_for_invalid_po,
    result_for_po_not_found,
    summarize,
)
from procurement_worker.validation import parse_invoice, parse_purchase_order
from tests.conftest import INVOICES, POS
from tests.unit.helpers import invoice, po


def _outcome(rules: RulesConfig, *codes: DiscrepancyCode) -> ComparisonOutcome:
    discs = [
        make_discrepancy(
            rules,
            CheckId.TOTAL,
            f"S{i}",
            code,
            field="f",
            invoice_value=None,
            reference_value=None,
            difference=Decimal("1"),
            amount_impact=Decimal("1.00"),
            message_args={
                "po_id": "P",
                "invoice_id": "I",
                "supplier_id": "S",
                "allowed": "OPEN",
                "item_id": "X",
                "currency": "INR",
                "rate": "0.18",
                "details": "d",
            },
        )
        for i, code in enumerate(codes)
    ]
    return ComparisonOutcome(checks=[], discrepancies=discs)


def test_precedence(rules: RulesConfig) -> None:
    c = DiscrepancyCode
    assert classify(_outcome(rules), rules) is ReconciliationStatus.MATCHED
    assert classify(_outcome(rules, c.QUANTITY_OVER), rules) is ReconciliationStatus.DISCREPANCY
    assert (
        classify(_outcome(rules, c.QUANTITY_OVER, c.MISSING_ITEM_ID), rules)
        is ReconciliationStatus.INCOMPLETE_DATA
    )
    assert (
        classify(_outcome(rules, c.MISSING_ITEM_ID, c.SUPPLIER_MISMATCH, c.TAX_MISMATCH), rules)
        is ReconciliationStatus.BLOCKED
    )


def test_matched_does_not_require_review(rules: RulesConfig) -> None:
    res = reconcile(invoice("1040", rules), po("501", rules), rules)
    assert res.status is ReconciliationStatus.MATCHED
    assert res.requires_human_review is False
    assert res.rules_version == rules.rules_version
    assert res.po_version == 1


def test_summary_is_deterministic_and_bounded(rules: RulesConfig) -> None:
    inv, p = invoice("1024", rules), po("501", rules)
    out = compare(inv, p, rules)
    a = summarize(ReconciliationStatus.DISCREPANCY, out, inv, p)
    b = summarize(ReconciliationStatus.DISCREPANCY, out, inv, p)
    assert a == b
    assert len(a) <= 600
    assert a.startswith("DISCREPANCY: invoice INV-1024 vs PO PO-501 v1. 1 discrepancy (HIGH: 1).")


def test_summary_orders_by_severity(rules: RulesConfig) -> None:
    c = DiscrepancyCode
    out = _outcome(rules, c.TAX_MISMATCH, c.SUPPLIER_MISMATCH)
    text = summarize(ReconciliationStatus.BLOCKED, out, None, None, invoice_id="I", po_id="P")
    assert text.index("Supplier on invoice") < text.index("Tax ")
    assert "(CRITICAL: 1, MEDIUM: 1)" in text


def test_result_for_po_not_found(rules: RulesConfig) -> None:
    res = result_for_po_not_found(invoice("1027", rules), rules)
    assert res.status is ReconciliationStatus.PO_NOT_FOUND
    assert [d.discrepancy_id for d in res.discrepancies] == ["PO_EXISTS:HEADER"]
    assert res.discrepancies[0].message == "No purchase order found for reference PO-999."
    assert res.po_version is None
    assert res.requires_human_review is True


def test_result_for_invalid_po(rules: RulesConfig) -> None:
    inv = invoice("1037", rules)
    po_res = parse_purchase_order(load_json_file(POS / "po_506.json"), rules)
    res = result_for_invalid_po(inv, po_res.issues, rules, po_version=1)
    assert res.status is ReconciliationStatus.BLOCKED
    d = res.discrepancies[0]
    assert (d.discrepancy_id, d.code) == ("PO_VALID:HEADER", DiscrepancyCode.PO_INVALID)
    assert d.blocks_approval is True
    assert d.message.startswith("PO record PO-506 failed validation: ")
    assert "supplier_id" in d.message


def test_result_for_incomplete_invoice(rules: RulesConfig) -> None:
    raw = load_json_file(INVOICES / "invoice_1038.json")
    parsed = parse_invoice(raw, rules, today=date(2026, 12, 19))
    res = result_for_incomplete_invoice(raw, parsed.issues, rules)
    assert res.status is ReconciliationStatus.INCOMPLETE_DATA
    d = res.discrepancies[0]
    assert (d.discrepancy_id, d.code) == ("REQUIRED_FIELDS:HEADER", DiscrepancyCode.MISSING_FIELD)
    assert d.message == "Required field po_id is missing."
    assert res.invoice_id == "INV-1038"
    assert res.po_id is None


def test_incomplete_groups_fields_per_scope(rules: RulesConfig) -> None:
    raw = load_json_file(INVOICES / "invoice_1024.json")
    del raw["po_id"]
    del raw["currency"]
    del raw["line_items"][0]["description"]
    parsed = parse_invoice(raw, rules, today=date(2026, 12, 19))
    assert parsed.status is ReconciliationStatus.INCOMPLETE_DATA
    res = result_for_incomplete_invoice(raw, parsed.issues, rules)
    ids = [d.discrepancy_id for d in res.discrepancies]
    assert ids == ["REQUIRED_FIELDS:HEADER", "REQUIRED_FIELDS:INV-L1"]
    assert len(set(ids)) == len(ids)
