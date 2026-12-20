"""T1.6: deterministic comparisons with evidence for all rules."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from procurement_worker.config import RulesConfig, load_rules
from procurement_worker.models import (
    CheckId,
    CheckOutcome,
    ComparisonOutcome,
    Invoice,
    PurchaseOrder,
    Severity,
)
from procurement_worker.reconciliation import compare
from tests.conftest import RULES_PATH
from tests.unit.helpers import invoice, po

_RULES = load_rules(RULES_PATH)


def _run(inv: str, p: str, rules: RulesConfig, **kw: object) -> ComparisonOutcome:
    return compare(invoice(inv, rules), po(p, rules), rules, **kw)  # type: ignore[arg-type]


def _codes(outcome: ComparisonOutcome) -> list[tuple[str, str]]:
    return [(d.discrepancy_id, d.code.value) for d in outcome.discrepancies]


def _check(outcome: ComparisonOutcome, check_id: CheckId, scope: str = "HEADER"):  # type: ignore[no-untyped-def]
    return next(c for c in outcome.checks if c.check_id == check_id and c.scope == scope)


def test_appendix_a_quantity_over(rules: RulesConfig) -> None:
    out = _run("1024", "501", rules)
    assert len(out.discrepancies) == 1
    d = out.discrepancies[0]
    assert d.discrepancy_id == "QUANTITY:INV-L1"
    assert d.rule_id == "R-04"
    assert d.check_id is CheckId.QUANTITY
    assert d.code.value == "QUANTITY_OVER"
    assert d.invoice_value == "100"
    assert d.reference_value == "90"
    assert d.difference == Decimal("10")
    assert d.amount_impact == Decimal("5000.00")
    assert str(d.amount_impact) == "5000.00"
    assert d.severity is Severity.HIGH
    assert d.requires_human_review is True
    assert d.blocks_approval is False
    assert d.field == "line_items[INV-L1].quantity"
    assert d.message == (
        "Line INV-L1 (ITEM-100): invoice quantity 100 vs PO quantity 90 "
        "(difference +10; amount impact 5000.00 INR)."
    )
    pointers = [(e.source, e.record_id, e.record_version, e.pointer, e.value) for e in d.evidence]
    assert pointers == [
        ("invoice", "INV-1024", 1, "/line_items/0/quantity", "100"),
        ("purchase_order", "PO-501", 1, "/line_items/0/quantity_ordered", "90"),
    ]


def test_exact_match_without_tax(rules: RulesConfig) -> None:
    out = _run("1040", "501", rules)
    assert out.discrepancies == []
    assert _check(out, CheckId.TAX).outcome is CheckOutcome.NOT_APPLICABLE


def test_exact_match_with_tax(rules: RulesConfig) -> None:
    out = _run("1001", "502", rules)
    assert out.discrepancies == []
    tax = _check(out, CheckId.TAX)
    assert tax.outcome is CheckOutcome.PASS
    assert tax.reference_value == "4410.00"


def test_price_higher(rules: RulesConfig) -> None:
    out = _run("1025", "501", rules)
    assert _codes(out) == [("UNIT_PRICE:INV-L1", "PRICE_HIGHER")]
    d = out.discrepancies[0]
    assert str(d.difference) == "20.00"
    assert d.amount_impact == Decimal("1800.00")
    assert d.severity is Severity.HIGH


def test_quantity_under(rules: RulesConfig) -> None:
    out = _run("1036", "501", rules)
    assert _codes(out) == [("QUANTITY:INV-L1", "QUANTITY_UNDER")]
    d = out.discrepancies[0]
    assert d.difference == Decimal("-10")
    assert d.amount_impact == Decimal("-5000.00")
    assert d.severity is Severity.MEDIUM
    assert "difference -10;" in d.message


def test_supplier_mismatch_blocks(rules: RulesConfig) -> None:
    out = _run("1026", "501", rules)
    assert _codes(out) == [("SUPPLIER_ID:HEADER", "SUPPLIER_MISMATCH")]
    d = out.discrepancies[0]
    assert d.blocks_approval is True
    assert d.severity is Severity.CRITICAL
    assert d.rule_id == "R-01"


def test_currency_mismatch(rules: RulesConfig) -> None:
    out = _run("1028", "503", rules)
    assert _codes(out) == [("CURRENCY:HEADER", "CURRENCY_MISMATCH")]
    assert out.discrepancies[0].blocks_approval is True


def test_line_total_mismatch_only(rules: RulesConfig) -> None:
    out = _run("1031", "501", rules)
    assert _codes(out) == [("LINE_TOTAL:INV-L1", "LINE_TOTAL_MISMATCH")]
    d = out.discrepancies[0]
    assert str(d.difference) == "500.00"
    assert any(e.source == "computed" for e in d.evidence)


def test_po_not_open(rules: RulesConfig) -> None:
    out = _run("1032", "504", rules)
    assert _codes(out) == [("PO_STATUS:HEADER", "PO_NOT_OPEN")]
    assert out.discrepancies[0].message == (
        "PO PO-504 has status CLOSED; only OPEN POs can be invoiced."
    )


def test_ambiguous_line(rules: RulesConfig) -> None:
    out = _run("1033", "505", rules)
    assert _codes(out) == [("LINE_MATCH:INV-L1", "AMBIGUOUS_LINE")]
    assert len(out.discrepancies[0].evidence) == 3  # invoice line + both PO lines


def test_tax_mismatch(rules: RulesConfig) -> None:
    out = _run("1034", "502", rules)
    assert _codes(out) == [("TAX:HEADER", "TAX_MISMATCH")]
    d = out.discrepancies[0]
    assert str(d.difference) == "-410.00"
    assert d.reference_value == "4410.00"
    assert "at PO tax rate 0.18" in d.message


def test_tax_unverifiable(rules: RulesConfig) -> None:
    out = _run("1039", "501", rules)
    assert _codes(out) == [("TAX:HEADER", "TAX_UNVERIFIABLE")]
    assert out.discrepancies[0].invoice_value == "900.00"


def test_missing_item_id(rules: RulesConfig) -> None:
    out = _run("1029", "501", rules)
    assert _codes(out) == [("REQUIRED_FIELDS:INV-L1", "MISSING_ITEM_ID")]
    # The PO line was not matched, so it is recorded as a NOTE (never a discrepancy).
    note = _check(out, CheckId.LINE_MATCH, "PO:PO-L1")
    assert note.outcome is CheckOutcome.NOTE


def test_unmatched_line(rules: RulesConfig) -> None:
    inv = invoice("1040", rules)
    line = inv.line_items[0].model_copy(update={"item_id": "ITEM-999"})
    inv = inv.model_copy(update={"line_items": [line]})
    out = compare(inv, po("501", rules), rules)
    assert _codes(out) == [("LINE_MATCH:INV-L1", "UNMATCHED_LINE")]


def test_description_difference_is_only_a_note(rules: RulesConfig) -> None:
    out = _run("1035", "501", rules)
    assert _codes(out) == [("QUANTITY:INV-L1", "QUANTITY_OVER")]
    assert _check(out, CheckId.DESCRIPTION, "INV-L1").outcome is CheckOutcome.NOTE


def test_duplicate_invoice(rules: RulesConfig) -> None:
    out = _run("1040", "501", rules, duplicate_workflow_ids=("wf-x",))
    assert _codes(out) == [("DUPLICATE_INVOICE:HEADER", "DUPLICATE_INVOICE")]
    d = out.discrepancies[0]
    assert d.message == "Invoice INV-1040 from SUP-001 already exists in workflow(s) wf-x."
    assert any(e.source == "workflow_registry" for e in d.evidence)


def test_record_versions_flow_into_evidence(rules: RulesConfig) -> None:
    out = _run("1024", "501", rules, invoice_version=3)
    assert out.discrepancies[0].evidence[0].record_version == 3


def test_deterministic(rules: RulesConfig) -> None:
    assert _run("1024", "501", rules).model_dump() == _run("1024", "501", rules).model_dump()


@pytest.mark.parametrize("pair", [("1024", "501"), ("1001", "502"), ("1034", "502")])
def test_no_float_values(pair: tuple[str, str], rules: RulesConfig) -> None:
    out = _run(*pair, rules)
    for c in out.checks:
        assert not isinstance(c.difference, float)
    for d in out.discrepancies:
        assert not isinstance(d.amount_impact, float)


# ---- Property: an invoice generated from a valid PO has zero discrepancies -------------

_ids = st.from_regex(r"ITEM-[0-9]{3}", fullmatch=True)
_qty = st.decimals(min_value=Decimal("0.001"), max_value=Decimal("100000"), places=3)
_price = st.decimals(min_value=Decimal("0"), max_value=Decimal("100000"), places=2)


@st.composite
def _po_and_invoice(draw: st.DrawFn) -> tuple[PurchaseOrder, Invoice]:
    items = draw(st.lists(_ids, min_size=1, max_size=5, unique=True))
    po_lines = []
    inv_lines = []
    for k, item in enumerate(items):
        q, p = draw(_qty), draw(_price)
        po_lines.append(
            {
                "line_id": f"PO-L{k + 1}",
                "item_id": item,
                "description": f"Item {item}",
                "quantity_ordered": str(q),
                "unit_price": str(p),
            }
        )
        # Suppliers must round as configured (ROUND_HALF_UP), not banker's rounding (D-03).
        total = (q * p).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        inv_lines.append(
            {
                "line_id": f"INV-L{k + 1}",
                "item_id": item,
                "description": f"item {item} ",
                "quantity": str(q),
                "unit_price": str(p),
                "line_total": str(total),
            }
        )
    subtotal = sum((Decimal(li["line_total"]) for li in inv_lines), Decimal("0"))
    purchase_order = PurchaseOrder.model_validate(
        {
            "po_id": "PO-1",
            "supplier_id": "SUP-1",
            "currency": "INR",
            "status": "OPEN",
            "version": 1,
            "line_items": po_lines,
        }
    )
    inv = Invoice.model_validate(
        {
            "invoice_id": "INV-1",
            "supplier_id": "SUP-1",
            "po_id": "PO-1",
            "currency": "INR",
            "invoice_date": "2026-12-18",
            "line_items": inv_lines,
            "subtotal": str(subtotal),
            "tax_amount": "0.00",
            "total_amount": str(subtotal),
        }
    )
    return purchase_order, inv


@settings(max_examples=150)
@given(pair=_po_and_invoice())
def test_generated_matching_invoice_has_no_discrepancies(
    pair: tuple[PurchaseOrder, Invoice],
) -> None:
    purchase_order, inv = pair
    out = compare(inv, purchase_order, _RULES)
    assert out.discrepancies == []
