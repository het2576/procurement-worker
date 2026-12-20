"""Pure compare / classify / summarise (PRD §24).

Deterministic and side-effect free: no I/O, no logging, no clock, no LLM, no LangGraph.
All arithmetic goes through ``money``. Same input → identical output (including IDs).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from procurement_worker import money
from procurement_worker.models import (
    CheckId,
    CheckOutcome,
    ComparisonOutcome,
    Discrepancy,
    DiscrepancyCode,
    EvidenceRef,
    FieldComparison,
    Invoice,
    InvoiceLineItem,
    PurchaseOrder,
    PurchaseOrderLineItem,
    ReconciliationResult,
    ReconciliationStatus,
    ValidationIssue,
)

if TYPE_CHECKING:
    from procurement_worker.config import RulesConfig

HEADER = "HEADER"
SUMMARY_MAX = 600
DETAILS_MAX = 200

RULE_IDS: dict[DiscrepancyCode, str] = {
    DiscrepancyCode.SUPPLIER_MISMATCH: "R-01",
    DiscrepancyCode.PO_NOT_FOUND: "R-02",
    DiscrepancyCode.CURRENCY_MISMATCH: "R-03",
    DiscrepancyCode.QUANTITY_OVER: "R-04",
    DiscrepancyCode.QUANTITY_UNDER: "R-04",
    DiscrepancyCode.PRICE_HIGHER: "R-05",
    DiscrepancyCode.PRICE_LOWER: "R-05",
    DiscrepancyCode.TAX_MISMATCH: "R-06",
    DiscrepancyCode.TAX_UNVERIFIABLE: "R-06",
    DiscrepancyCode.LINE_TOTAL_MISMATCH: "R-07",
    DiscrepancyCode.SUBTOTAL_MISMATCH: "R-07",
    DiscrepancyCode.TOTAL_MISMATCH: "R-07",
    DiscrepancyCode.MISSING_FIELD: "R-08",
    DiscrepancyCode.MISSING_ITEM_ID: "R-08",
    DiscrepancyCode.UNMATCHED_LINE: "R-10",
    DiscrepancyCode.AMBIGUOUS_LINE: "R-10",
    DiscrepancyCode.PO_INVALID: "R-10",
    DiscrepancyCode.PO_NOT_OPEN: "R-11",
    DiscrepancyCode.DUPLICATE_INVOICE: "R-12",
}

_QTY = (
    "Line {scope} ({item_id}): invoice quantity {invoice_value} vs PO quantity {reference_value} "
    "(difference {difference:+}; amount impact {amount_impact} {currency})."
)
_PRICE = (
    "Line {scope} ({item_id}): invoice unit price {invoice_value} vs PO unit price "
    "{reference_value} (difference {difference:+}; amount impact {amount_impact} {currency})."
)

# The single source of discrepancy messages (§24.3).
MESSAGE_TEMPLATES: dict[DiscrepancyCode, str] = {
    DiscrepancyCode.SUPPLIER_MISMATCH: (
        "Supplier on invoice ({invoice_value}) does not match supplier on PO ({reference_value})."
    ),
    DiscrepancyCode.CURRENCY_MISMATCH: (
        "Invoice currency {invoice_value} differs from PO currency {reference_value}."
    ),
    DiscrepancyCode.PO_NOT_OPEN: (
        "PO {po_id} has status {reference_value}; only {allowed} POs can be invoiced."
    ),
    DiscrepancyCode.DUPLICATE_INVOICE: (
        "Invoice {invoice_id} from {supplier_id} already exists in workflow(s) {reference_value}."
    ),
    DiscrepancyCode.UNMATCHED_LINE: "Line {scope}: item {invoice_value} is not on PO {po_id}.",
    DiscrepancyCode.AMBIGUOUS_LINE: (
        "Line {scope}: item {invoice_value} matches more than one line; it cannot be matched "
        "safely."
    ),
    DiscrepancyCode.MISSING_ITEM_ID: (
        "Line {scope} has no item ID; matching by description is not allowed."
    ),
    DiscrepancyCode.MISSING_FIELD: "Required field {field} is missing.",
    DiscrepancyCode.QUANTITY_OVER: _QTY,
    DiscrepancyCode.QUANTITY_UNDER: _QTY,
    DiscrepancyCode.PRICE_HIGHER: _PRICE,
    DiscrepancyCode.PRICE_LOWER: _PRICE,
    DiscrepancyCode.LINE_TOTAL_MISMATCH: (
        "Line {scope}: line total {invoice_value} vs quantity × unit price {reference_value} "
        "(difference {difference:+})."
    ),
    DiscrepancyCode.SUBTOTAL_MISMATCH: (
        "Subtotal {invoice_value} vs sum of line totals {reference_value} "
        "(difference {difference:+})."
    ),
    DiscrepancyCode.TOTAL_MISMATCH: (
        "Total {invoice_value} vs subtotal + tax {reference_value} (difference {difference:+})."
    ),
    DiscrepancyCode.TAX_MISMATCH: (
        "Tax {invoice_value} vs expected {reference_value} at PO tax rate {rate} "
        "(difference {difference:+})."
    ),
    DiscrepancyCode.TAX_UNVERIFIABLE: (
        "Invoice charges tax {invoice_value} but PO {po_id} has no tax rate; tax cannot be "
        "verified."
    ),
    DiscrepancyCode.PO_NOT_FOUND: "No purchase order found for reference {invoice_value}.",
    DiscrepancyCode.PO_INVALID: "PO record {reference_value} failed validation: {details}.",
}


# ---------------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------------


def _s(value: Decimal | str | None) -> str | None:
    return None if value is None else str(value)


class _Builder:
    """Accumulates checks and discrepancies in a fixed order."""

    def __init__(self, rules: RulesConfig, currency: str | None) -> None:
        self.rules = rules
        self.currency = currency
        self.checks: list[FieldComparison] = []
        self.discrepancies: list[Discrepancy] = []

    def check(
        self,
        check_id: CheckId,
        scope: str,
        outcome: CheckOutcome,
        *,
        invoice_value: str | None = None,
        reference_value: str | None = None,
        difference: Decimal | None = None,
        tolerance: Decimal | None = None,
        evidence: Sequence[EvidenceRef] = (),
        note: str | None = None,
    ) -> None:
        self.checks.append(
            FieldComparison(
                check_id=check_id,
                scope=scope,
                outcome=outcome,
                invoice_value=invoice_value,
                reference_value=reference_value,
                difference=difference,
                tolerance=tolerance,
                evidence=list(evidence),
                note=note,
            )
        )

    def fail(
        self,
        check_id: CheckId,
        scope: str,
        code: DiscrepancyCode,
        *,
        field: str,
        invoice_value: str | None = None,
        reference_value: str | None = None,
        difference: Decimal | None = None,
        amount_impact: Decimal | None = None,
        tolerance: Decimal | None = None,
        evidence: Sequence[EvidenceRef] = (),
        message_args: Mapping[str, Any] | None = None,
    ) -> None:
        self.check(
            check_id,
            scope,
            CheckOutcome.FAIL,
            invoice_value=invoice_value,
            reference_value=reference_value,
            difference=difference,
            tolerance=tolerance,
            evidence=evidence,
        )
        self.discrepancies.append(
            make_discrepancy(
                self.rules,
                check_id,
                scope,
                code,
                field=field,
                invoice_value=invoice_value,
                reference_value=reference_value,
                difference=difference,
                amount_impact=amount_impact,
                evidence=evidence,
                message_args={"currency": self.currency, **(message_args or {})},
            )
        )

    def outcome(self) -> ComparisonOutcome:
        return ComparisonOutcome(checks=self.checks, discrepancies=self.discrepancies)


def make_discrepancy(
    rules: RulesConfig,
    check_id: CheckId,
    scope: str,
    code: DiscrepancyCode,
    *,
    field: str,
    invoice_value: str | None,
    reference_value: str | None,
    difference: Decimal | None = None,
    amount_impact: Decimal | None = None,
    evidence: Sequence[EvidenceRef] = (),
    message_args: Mapping[str, Any] | None = None,
) -> Discrepancy:
    args: dict[str, Any] = {
        "scope": scope,
        "field": field,
        "invoice_value": invoice_value,
        "reference_value": reference_value,
        "difference": difference,
        "amount_impact": amount_impact,
        **(message_args or {}),
    }
    return Discrepancy(
        discrepancy_id=f"{check_id}:{scope}",
        rule_id=RULE_IDS[code],
        check_id=check_id,
        code=code,
        scope=scope,
        field=field,
        invoice_value=invoice_value,
        reference_value=reference_value,
        difference=difference,
        amount_impact=amount_impact,
        severity=rules.severity[code],
        message=MESSAGE_TEMPLATES[code].format(**args),
        evidence=list(evidence),
        requires_human_review=True,
        blocks_approval=code in rules.classification.blocking_codes,
    )


# ---------------------------------------------------------------------------------
# compare()
# ---------------------------------------------------------------------------------


def _norm_text(text: str) -> str:
    return " ".join(text.split()).casefold()


def compare(
    invoice: Invoice,
    po: PurchaseOrder,
    rules: RulesConfig,
    *,
    invoice_version: int = 1,
    duplicate_workflow_ids: Sequence[str] = (),
) -> ComparisonOutcome:
    """Compare a validated invoice with a validated PO; return every check and discrepancy."""
    cur = invoice.currency
    b = _Builder(rules, cur)

    def inv_ref(pointer: str, value: Any) -> EvidenceRef:
        return EvidenceRef(
            source="invoice",
            record_id=invoice.invoice_id,
            record_version=invoice_version,
            pointer=pointer,
            value=_s(value),
        )

    def po_ref(pointer: str, value: Any) -> EvidenceRef:
        return EvidenceRef(
            source="purchase_order",
            record_id=po.po_id,
            record_version=po.version,
            pointer=pointer,
            value=_s(value),
        )

    def computed(pointer: str, value: Any) -> EvidenceRef:
        return EvidenceRef(
            source="computed",
            record_id=invoice.invoice_id,
            record_version=invoice_version,
            pointer=pointer,
            value=_s(value),
        )

    tolerance = rules.currency(cur).amount_tolerance
    common = {"po_id": po.po_id, "invoice_id": invoice.invoice_id}

    # ---- 1. Header ---------------------------------------------------------------
    ev = [inv_ref("/supplier_id", invoice.supplier_id), po_ref("/supplier_id", po.supplier_id)]
    if invoice.supplier_id == po.supplier_id:
        b.check(
            CheckId.SUPPLIER_ID,
            HEADER,
            CheckOutcome.PASS,
            invoice_value=invoice.supplier_id,
            reference_value=po.supplier_id,
            evidence=ev,
        )
    else:
        b.fail(
            CheckId.SUPPLIER_ID,
            HEADER,
            DiscrepancyCode.SUPPLIER_MISMATCH,
            field="supplier_id",
            invoice_value=invoice.supplier_id,
            reference_value=po.supplier_id,
            evidence=ev,
        )

    if invoice.po_id != po.po_id:  # the repository looks POs up by this id
        raise ValueError(f"PO {po.po_id} does not match invoice reference {invoice.po_id}")
    b.check(
        CheckId.PO_REFERENCE,
        HEADER,
        CheckOutcome.PASS,
        invoice_value=invoice.po_id,
        reference_value=po.po_id,
        evidence=[inv_ref("/po_id", invoice.po_id), po_ref("/po_id", po.po_id)],
    )

    ev = [inv_ref("/currency", invoice.currency), po_ref("/currency", po.currency)]
    if invoice.currency == po.currency:
        b.check(
            CheckId.CURRENCY,
            HEADER,
            CheckOutcome.PASS,
            invoice_value=invoice.currency,
            reference_value=po.currency,
            evidence=ev,
        )
    else:
        b.fail(
            CheckId.CURRENCY,
            HEADER,
            DiscrepancyCode.CURRENCY_MISMATCH,
            field="currency",
            invoice_value=invoice.currency,
            reference_value=po.currency,
            evidence=ev,
        )

    allowed = rules.matching.allowed_po_statuses
    ev = [po_ref("/status", po.status.value)]
    if po.status.value in allowed:
        b.check(
            CheckId.PO_STATUS,
            HEADER,
            CheckOutcome.PASS,
            reference_value=po.status.value,
            evidence=ev,
        )
    else:
        b.fail(
            CheckId.PO_STATUS,
            HEADER,
            DiscrepancyCode.PO_NOT_OPEN,
            field="purchase_order.status",
            reference_value=po.status.value,
            evidence=ev,
            message_args={**common, "allowed": "/".join(allowed)},
        )

    if duplicate_workflow_ids:
        dupes = ", ".join(sorted(duplicate_workflow_ids))
        ev = [inv_ref("/invoice_id", invoice.invoice_id)] + [
            EvidenceRef(
                source="workflow_registry",
                record_id=wf,
                record_version=None,
                pointer="/invoice_id",
                value=invoice.invoice_id,
            )
            for wf in sorted(duplicate_workflow_ids)
        ]
        b.fail(
            CheckId.DUPLICATE_INVOICE,
            HEADER,
            DiscrepancyCode.DUPLICATE_INVOICE,
            field="invoice_id",
            invoice_value=invoice.invoice_id,
            reference_value=dupes,
            evidence=ev,
            message_args={**common, "supplier_id": invoice.supplier_id},
        )
    else:
        b.check(
            CheckId.DUPLICATE_INVOICE, HEADER, CheckOutcome.PASS, invoice_value=invoice.invoice_id
        )

    # ---- 2. Line matching (item_id only, D-01) --------------------------------------
    inv_item_count: dict[str, int] = defaultdict(int)
    for line in invoice.line_items:
        if line.item_id is not None:
            inv_item_count[line.item_id] += 1
    po_by_item: dict[str, list[tuple[int, PurchaseOrderLineItem]]] = defaultdict(list)
    for j, po_line in enumerate(po.line_items):
        if po_line.item_id is not None:
            po_by_item[po_line.item_id].append((j, po_line))

    matched: list[tuple[int, InvoiceLineItem, int, PurchaseOrderLineItem]] = []
    for i, line in enumerate(invoice.line_items):
        scope = line.line_id
        if line.item_id is None:
            b.fail(
                CheckId.REQUIRED_FIELDS,
                scope,
                DiscrepancyCode.MISSING_ITEM_ID,
                field=f"line_items[{scope}].item_id",
                evidence=[inv_ref(f"/line_items/{i}/item_id", None)],
            )
            continue
        candidates = po_by_item.get(line.item_id, [])
        item_ev = [inv_ref(f"/line_items/{i}/item_id", line.item_id)]
        if inv_item_count[line.item_id] > 1 or len(candidates) > 1:
            b.fail(
                CheckId.LINE_MATCH,
                scope,
                DiscrepancyCode.AMBIGUOUS_LINE,
                field=f"line_items[{scope}].item_id",
                invoice_value=line.item_id,
                evidence=item_ev
                + [po_ref(f"/line_items/{j}/item_id", pl.item_id) for j, pl in candidates],
                message_args=common,
            )
            continue
        if not candidates:
            b.fail(
                CheckId.LINE_MATCH,
                scope,
                DiscrepancyCode.UNMATCHED_LINE,
                field=f"line_items[{scope}].item_id",
                invoice_value=line.item_id,
                evidence=item_ev,
                message_args=common,
            )
            continue
        j, po_line = candidates[0]
        b.check(
            CheckId.LINE_MATCH,
            scope,
            CheckOutcome.PASS,
            invoice_value=line.item_id,
            reference_value=po_line.line_id,
            evidence=[*item_ev, po_ref(f"/line_items/{j}/item_id", po_line.item_id)],
        )
        matched.append((i, line, j, po_line))

    invoiced_items = set(inv_item_count)
    for j, po_line in enumerate(po.line_items):
        if po_line.item_id is None or po_line.item_id not in invoiced_items:
            b.check(
                CheckId.LINE_MATCH,
                f"PO:{po_line.line_id}",
                CheckOutcome.NOTE,
                reference_value=po_line.item_id,
                evidence=[po_ref(f"/line_items/{j}", po_line.line_id)],
                note="PO line not invoiced (partial invoicing is allowed, D-02).",
            )

    # ---- 3. Matched pairs ---------------------------------------------------------
    for i, line, j, po_line in matched:
        scope = line.line_id
        line_args = {**common, "item_id": line.item_id}

        diff = money.subtract(line.quantity, po_line.quantity_ordered)
        ev = [
            inv_ref(f"/line_items/{i}/quantity", line.quantity),
            po_ref(f"/line_items/{j}/quantity_ordered", po_line.quantity_ordered),
        ]
        if diff == 0:
            b.check(
                CheckId.QUANTITY,
                scope,
                CheckOutcome.PASS,
                invoice_value=str(line.quantity),
                reference_value=str(po_line.quantity_ordered),
                difference=diff,
                evidence=ev,
            )
        else:
            impact = money.quantize_amount(money.multiply(diff, po_line.unit_price), cur, rules)
            b.fail(
                CheckId.QUANTITY,
                scope,
                DiscrepancyCode.QUANTITY_OVER if diff > 0 else DiscrepancyCode.QUANTITY_UNDER,
                field=f"line_items[{scope}].quantity",
                invoice_value=str(line.quantity),
                reference_value=str(po_line.quantity_ordered),
                difference=diff,
                amount_impact=impact,
                evidence=ev,
                message_args={
                    **line_args,
                    "amount_impact": money.format_amount(impact, cur, rules),
                },
            )

        diff = money.subtract(line.unit_price, po_line.unit_price)
        ev = [
            inv_ref(f"/line_items/{i}/unit_price", line.unit_price),
            po_ref(f"/line_items/{j}/unit_price", po_line.unit_price),
        ]
        if diff == 0:
            b.check(
                CheckId.UNIT_PRICE,
                scope,
                CheckOutcome.PASS,
                invoice_value=str(line.unit_price),
                reference_value=str(po_line.unit_price),
                difference=diff,
                evidence=ev,
            )
        else:
            impact = money.quantize_amount(money.multiply(diff, line.quantity), cur, rules)
            b.fail(
                CheckId.UNIT_PRICE,
                scope,
                DiscrepancyCode.PRICE_HIGHER if diff > 0 else DiscrepancyCode.PRICE_LOWER,
                field=f"line_items[{scope}].unit_price",
                invoice_value=str(line.unit_price),
                reference_value=str(po_line.unit_price),
                difference=diff,
                amount_impact=impact,
                evidence=ev,
                message_args={
                    **line_args,
                    "amount_impact": money.format_amount(impact, cur, rules),
                },
            )

        expected = money.line_amount(line.quantity, line.unit_price, cur, rules)
        diff = money.subtract(line.line_total, expected)
        ev = [
            inv_ref(f"/line_items/{i}/line_total", line.line_total),
            computed(f"/line_items/{i}/expected_line_total", expected),
        ]
        if money.amounts_equal(line.line_total, expected, cur, rules):
            b.check(
                CheckId.LINE_TOTAL,
                scope,
                CheckOutcome.PASS,
                invoice_value=str(line.line_total),
                reference_value=str(expected),
                difference=diff,
                tolerance=tolerance,
                evidence=ev,
            )
        else:
            b.fail(
                CheckId.LINE_TOTAL,
                scope,
                DiscrepancyCode.LINE_TOTAL_MISMATCH,
                field=f"line_items[{scope}].line_total",
                invoice_value=str(line.line_total),
                reference_value=str(expected),
                difference=diff,
                tolerance=tolerance,
                evidence=ev,
                message_args=line_args,
            )

        if rules.matching.compare_descriptions:
            same = _norm_text(line.description) == _norm_text(po_line.description)
            b.check(
                CheckId.DESCRIPTION,
                scope,
                CheckOutcome.PASS if same else CheckOutcome.NOTE,
                evidence=[
                    inv_ref(f"/line_items/{i}/description", None),
                    po_ref(f"/line_items/{j}/description", None),
                ],
                note=None if same else "Descriptions differ (informational only, R-13).",
            )

    # ---- 4. Totals ----------------------------------------------------------------
    line_sum = money.sum_amounts(li.line_total for li in invoice.line_items)
    diff = money.subtract(invoice.subtotal, line_sum)
    ev = [inv_ref("/subtotal", invoice.subtotal), computed("/expected_subtotal", line_sum)]
    if money.amounts_equal(invoice.subtotal, line_sum, cur, rules):
        b.check(
            CheckId.SUBTOTAL,
            HEADER,
            CheckOutcome.PASS,
            invoice_value=str(invoice.subtotal),
            reference_value=str(line_sum),
            difference=diff,
            tolerance=tolerance,
            evidence=ev,
        )
    else:
        b.fail(
            CheckId.SUBTOTAL,
            HEADER,
            DiscrepancyCode.SUBTOTAL_MISMATCH,
            field="subtotal",
            invoice_value=str(invoice.subtotal),
            reference_value=str(line_sum),
            difference=diff,
            tolerance=tolerance,
            evidence=ev,
        )

    expected_total = money.add(invoice.subtotal, invoice.tax_amount)
    diff = money.subtract(invoice.total_amount, expected_total)
    ev = [
        inv_ref("/total_amount", invoice.total_amount),
        computed("/expected_total", expected_total),
    ]
    if money.amounts_equal(invoice.total_amount, expected_total, cur, rules):
        b.check(
            CheckId.TOTAL,
            HEADER,
            CheckOutcome.PASS,
            invoice_value=str(invoice.total_amount),
            reference_value=str(expected_total),
            difference=diff,
            tolerance=tolerance,
            evidence=ev,
        )
    else:
        b.fail(
            CheckId.TOTAL,
            HEADER,
            DiscrepancyCode.TOTAL_MISMATCH,
            field="total_amount",
            invoice_value=str(invoice.total_amount),
            reference_value=str(expected_total),
            difference=diff,
            tolerance=tolerance,
            evidence=ev,
        )

    # ---- 5. Tax (header level, D-09) ------------------------------------------------
    tax = invoice.tax_amount
    if po.tax_rate is not None:
        expected_tax = money.expected_tax(invoice.subtotal, po.tax_rate, cur, rules)
        diff = money.subtract(tax, expected_tax)
        ev = [
            inv_ref("/tax_amount", tax),
            po_ref("/tax_rate", po.tax_rate),
            computed("/expected_tax", expected_tax),
        ]
        if money.amounts_equal(tax, expected_tax, cur, rules):
            b.check(
                CheckId.TAX,
                HEADER,
                CheckOutcome.PASS,
                invoice_value=str(tax),
                reference_value=str(expected_tax),
                difference=diff,
                tolerance=tolerance,
                evidence=ev,
            )
        else:
            b.fail(
                CheckId.TAX,
                HEADER,
                DiscrepancyCode.TAX_MISMATCH,
                field="tax_amount",
                invoice_value=str(tax),
                reference_value=str(expected_tax),
                difference=diff,
                tolerance=tolerance,
                evidence=ev,
                message_args={"rate": str(po.tax_rate)},
            )
    elif tax == 0:
        b.check(
            CheckId.TAX,
            HEADER,
            CheckOutcome.NOT_APPLICABLE,
            invoice_value=str(tax),
            evidence=[inv_ref("/tax_amount", tax)],
            note="Zero tax and no PO tax rate.",
        )
    else:
        b.fail(
            CheckId.TAX,
            HEADER,
            DiscrepancyCode.TAX_UNVERIFIABLE,
            field="tax_amount",
            invoice_value=str(tax),
            evidence=[inv_ref("/tax_amount", tax)],
            message_args=common,
        )

    return b.outcome()


# ---------------------------------------------------------------------------------
# classify() / summarize() / reconcile()
# ---------------------------------------------------------------------------------


def classify(outcome: ComparisonOutcome, rules: RulesConfig) -> ReconciliationStatus:
    """§24.2 precedence: blocking > incomplete > discrepancy > matched."""
    codes = {d.code for d in outcome.discrepancies}
    if codes & set(rules.classification.blocking_codes):
        return ReconciliationStatus.BLOCKED
    if codes & set(rules.classification.incomplete_codes):
        return ReconciliationStatus.INCOMPLETE_DATA
    if codes:
        return ReconciliationStatus.DISCREPANCY
    return ReconciliationStatus.MATCHED


def ordered_discrepancies(discrepancies: Sequence[Discrepancy]) -> list[Discrepancy]:
    """Severity rank descending, then ``discrepancy_id``."""
    return sorted(discrepancies, key=lambda d: (-d.severity.rank, d.discrepancy_id))


def summarize(
    status: ReconciliationStatus,
    outcome: ComparisonOutcome,
    invoice: Invoice | None,
    po: PurchaseOrder | None,
    *,
    invoice_id: str | None = None,
    po_id: str | None = None,
) -> str:
    """Deterministic, template-based summary (<= 600 chars)."""
    inv_id = invoice.invoice_id if invoice is not None else (invoice_id or "(unknown)")
    if po is not None:
        po_part = f"PO {po.po_id} v{po.version}"
    else:
        ref = po_id or (invoice.po_id if invoice is not None else None)
        po_part = f"PO {ref}" if ref else "no PO"
    head = f"{status}: invoice {inv_id} vs {po_part}."
    discs = ordered_discrepancies(outcome.discrepancies)
    if not discs:
        passed = sum(1 for c in outcome.checks if c.outcome == CheckOutcome.PASS)
        return f"{head} All {passed} checks passed; no discrepancies."
    counts: dict[str, int] = defaultdict(int)
    for d in discs:
        counts[d.severity.value] += 1
    by_sev = ", ".join(
        f"{sev}: {counts[sev]}"
        for sev in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
        if counts.get(sev)
    )
    noun = "discrepancy" if len(discs) == 1 else "discrepancies"
    text = f"{head} {len(discs)} {noun} ({by_sev})."
    for d in discs:
        candidate = f"{text} {d.message}"
        if len(candidate) > SUMMARY_MAX:
            break
        text = candidate
    return text[:SUMMARY_MAX]


def reconcile(
    invoice: Invoice,
    po: PurchaseOrder,
    rules: RulesConfig,
    *,
    invoice_version: int = 1,
    duplicate_workflow_ids: Sequence[str] = (),
) -> ReconciliationResult:
    """compare + classify + summarize."""
    outcome = compare(
        invoice,
        po,
        rules,
        invoice_version=invoice_version,
        duplicate_workflow_ids=duplicate_workflow_ids,
    )
    return result_from_outcome(outcome, invoice, po, rules)


def result_from_outcome(
    outcome: ComparisonOutcome, invoice: Invoice, po: PurchaseOrder, rules: RulesConfig
) -> ReconciliationResult:
    """classify + summarize an existing comparison (used by ``classify_result``)."""
    status = classify(outcome, rules)
    return ReconciliationResult(
        status=status,
        invoice_id=invoice.invoice_id,
        po_id=po.po_id,
        po_version=po.version,
        currency=invoice.currency,
        checks=outcome.checks,
        discrepancies=outcome.discrepancies,
        requires_human_review=status != ReconciliationStatus.MATCHED,
        summary=summarize(status, outcome, invoice, po),
        rules_version=rules.rules_version,
    )


def _result(
    status: ReconciliationStatus,
    builder: _Builder,
    rules: RulesConfig,
    *,
    invoice: Invoice | None,
    invoice_id: str | None,
    po_id: str | None,
    po_version: int | None,
    currency: str | None,
) -> ReconciliationResult:
    outcome = builder.outcome()
    return ReconciliationResult(
        status=status,
        invoice_id=invoice_id,
        po_id=po_id,
        po_version=po_version,
        currency=currency,
        checks=outcome.checks,
        discrepancies=outcome.discrepancies,
        requires_human_review=True,
        summary=summarize(status, outcome, invoice, None, invoice_id=invoice_id, po_id=po_id),
        rules_version=rules.rules_version,
    )


def result_for_po_not_found(
    invoice: Invoice, rules: RulesConfig, *, invoice_version: int = 1
) -> ReconciliationResult:
    """R-02: the referenced PO does not exist. Never fabricate one."""
    b = _Builder(rules, invoice.currency)
    b.fail(
        CheckId.PO_EXISTS,
        HEADER,
        DiscrepancyCode.PO_NOT_FOUND,
        field="po_id",
        invoice_value=invoice.po_id,
        evidence=[
            EvidenceRef(
                source="invoice",
                record_id=invoice.invoice_id,
                record_version=invoice_version,
                pointer="/po_id",
                value=invoice.po_id,
            )
        ],
    )
    return _result(
        ReconciliationStatus.PO_NOT_FOUND,
        b,
        rules,
        invoice=invoice,
        invoice_id=invoice.invoice_id,
        po_id=invoice.po_id,
        po_version=None,
        currency=invoice.currency,
    )


def result_for_invalid_po(
    invoice: Invoice,
    issues: Sequence[ValidationIssue],
    rules: RulesConfig,
    *,
    po_version: int | None = None,
) -> ReconciliationResult:
    """R-10: the PO record itself is invalid → BLOCKED (``PO_INVALID``)."""
    details = "; ".join(i.message for i in issues) or "unknown validation error"
    if len(details) > DETAILS_MAX:
        details = details[: DETAILS_MAX - 1] + "…"
    b = _Builder(rules, invoice.currency)
    b.fail(
        CheckId.PO_VALID,
        HEADER,
        DiscrepancyCode.PO_INVALID,
        field="purchase_order",
        reference_value=invoice.po_id,
        evidence=[
            EvidenceRef(
                source="purchase_order",
                record_id=invoice.po_id,
                record_version=po_version,
                pointer=i.pointer,
                value=None,
            )
            for i in issues
        ],
        message_args={"details": details.rstrip(".")},
    )
    return _result(
        ReconciliationStatus.BLOCKED,
        b,
        rules,
        invoice=invoice,
        invoice_id=invoice.invoice_id,
        po_id=invoice.po_id,
        po_version=po_version,
        currency=invoice.currency,
    )


def _str_or_none(value: Any) -> str | None:
    return value.strip().upper() if isinstance(value, str) and value.strip() else None


def result_for_incomplete_invoice(
    raw_invoice: Mapping[str, Any],
    issues: Sequence[ValidationIssue],
    rules: RulesConfig,
    *,
    invoice_version: int = 1,
) -> ReconciliationResult:
    """R-08: required fields are missing → INCOMPLETE_DATA, one ``MISSING_FIELD`` per scope.

    Header-level missing fields share scope ``HEADER``; line-level ones use the line's
    ``line_id`` (or ``LINE<index>`` when the line id itself is missing). Several missing
    fields in one scope are reported together, so discrepancy IDs stay unique (§22.2).
    """
    invoice_id = _str_or_none(raw_invoice.get("invoice_id"))
    currency = _str_or_none(raw_invoice.get("currency"))
    lines = raw_invoice.get("line_items")
    by_scope: dict[str, list[ValidationIssue]] = defaultdict(list)
    for issue in issues:
        parts = issue.pointer.split("/")[1:]
        scope = HEADER
        if len(parts) >= 2 and parts[0] == "line_items" and parts[1].isdigit():
            idx = int(parts[1])
            line_id = None
            if isinstance(lines, list) and idx < len(lines) and isinstance(lines[idx], dict):
                line_id = _str_or_none(lines[idx].get("line_id"))
            scope = line_id or f"LINE{idx}"
        by_scope[scope].append(issue)

    b = _Builder(rules, currency)
    for scope in sorted(by_scope, key=lambda s: (s != HEADER, s)):
        scope_issues = by_scope[scope]
        fields = ", ".join(i.pointer.lstrip("/").replace("/", ".") for i in scope_issues)
        b.fail(
            CheckId.REQUIRED_FIELDS,
            scope,
            DiscrepancyCode.MISSING_FIELD,
            field=fields,
            evidence=[
                EvidenceRef(
                    source="invoice",
                    record_id=invoice_id or "(unknown)",
                    record_version=invoice_version,
                    pointer=i.pointer,
                    value=None,
                )
                for i in scope_issues
            ],
        )
    return _result(
        ReconciliationStatus.INCOMPLETE_DATA,
        b,
        rules,
        invoice=None,
        invoice_id=invoice_id,
        po_id=_str_or_none(raw_invoice.get("po_id")),
        po_version=None,
        currency=currency,
    )
