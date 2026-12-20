"""Schema + business validation -> issues; INVALID_INPUT vs INCOMPLETE_DATA.

Rules (PRD R-00, R-08, D-03, D-08, D-10):
- every Pydantic error of type ``missing`` → ``INCOMPLETE_DATA`` (do not guess);
- any other schema error → ``INVALID_INPUT``;
- if the schema passes, business checks run; each failure → ``INVALID_INPUT``:
  unsupported currency, too many decimals (never rounded silently), future date.

Pure functions: ``today`` is passed in; the raw payload is never mutated.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

from procurement_worker import money
from procurement_worker.models import (
    Invoice,
    PurchaseOrder,
    ReconciliationStatus,
    StrictModel,
    ValidationIssue,
)

if TYPE_CHECKING:
    from procurement_worker.config import RulesConfig

PREVIEW_CHARS = 80

Source = Literal["invoice", "purchase_order"]


class InvoiceParseResult(StrictModel):
    invoice: Invoice | None
    issues: list[ValidationIssue]
    status: ReconciliationStatus | None  # None when valid


class POParseResult(StrictModel):
    purchase_order: PurchaseOrder | None
    issues: list[ValidationIssue]


# ---- Pointer helpers -----------------------------------------------------------------


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def json_pointer(loc: Sequence[int | str]) -> str:
    """RFC 6901 pointer from a Pydantic ``loc`` (``("a", 0, "q")`` → ``/a/0/q``)."""
    return "".join("/" + _escape(str(part)) for part in loc)


def _dotted(loc: Sequence[int | str]) -> str:
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += ("." if out else "") + part
    return out or "(record)"


def _preview(value: Any) -> str | None:
    if value is None:
        return None
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= PREVIEW_CHARS else text[: PREVIEW_CHARS - 1] + "…"


def _issues_from_error(source: Source, exc: ValidationError) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for err in exc.errors(include_url=False):
        # Pydantic's loc may include the annotated-type tag (e.g. "function-after[...]");
        # keep only real path parts.
        loc = [p for p in err["loc"] if isinstance(p, int) or "[" not in p]
        field = _dotted(loc)
        etype = err["type"]
        if etype == "missing":
            message = f"Field '{field}' is required but missing."
            preview = None
        else:
            detail = str(err["msg"]).removeprefix("Value error, ")
            message = f"Field '{field}' is invalid: {detail}."
            preview = None if isinstance(err.get("input"), dict) else _preview(err.get("input"))
        issues.append(
            ValidationIssue(
                source=source,
                pointer=json_pointer(loc),
                error_type=etype,
                message=message,
                input_preview=preview,
            )
        )
    return issues


def _business_issue(
    source: Source, pointer: str, error_type: str, message: str, value: Any
) -> ValidationIssue:
    return ValidationIssue(
        source=source,
        pointer=pointer,
        error_type=error_type,
        message=message,
        input_preview=_preview(None if value is None else str(value)),
    )


# ---- Invoice ---------------------------------------------------------------------------


def _invoice_business_issues(
    invoice: Invoice, rules: RulesConfig, today: date
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if invoice.currency not in rules.currencies:
        issues.append(
            _business_issue(
                "invoice",
                "/currency",
                "unsupported_currency",
                f"Field 'currency' is invalid: {invoice.currency} is not a configured currency "
                f"(expected one of {', '.join(sorted(rules.currencies))}).",
                invoice.currency,
            )
        )
        precision = None
    else:
        precision = rules.currency(invoice.currency).precision

    max_price = rules.money.max_unit_price_decimal_places
    max_qty = rules.money.max_quantity_decimal_places

    def places(pointer: str, field: str, value: Decimal, limit: int | None, what: str) -> None:
        if limit is not None and money.decimal_places(value) > limit:
            issues.append(
                _business_issue(
                    "invoice",
                    pointer,
                    "too_many_decimals",
                    f"Field '{field}' is invalid: {value} has more than {limit} decimal "
                    f"places allowed for {what}; it is not rounded automatically.",
                    value,
                )
            )

    for i, line in enumerate(invoice.line_items):
        places(
            f"/line_items/{i}/quantity",
            f"line_items[{i}].quantity",
            line.quantity,
            max_qty,
            "quantities",
        )
        places(
            f"/line_items/{i}/unit_price",
            f"line_items[{i}].unit_price",
            line.unit_price,
            max_price,
            "unit prices",
        )
        places(
            f"/line_items/{i}/line_total",
            f"line_items[{i}].line_total",
            line.line_total,
            precision,
            f"{invoice.currency} amounts",
        )
    for name in ("subtotal", "tax_amount", "total_amount"):
        places(f"/{name}", name, getattr(invoice, name), precision, f"{invoice.currency} amounts")

    if invoice.invoice_date > today:
        issues.append(
            _business_issue(
                "invoice",
                "/invoice_date",
                "future_date",
                f"Field 'invoice_date' is invalid: {invoice.invoice_date.isoformat()} is after "
                f"today ({today.isoformat()}).",
                invoice.invoice_date.isoformat(),
            )
        )
    return issues


def parse_invoice(raw: Mapping[str, Any], rules: RulesConfig, *, today: date) -> InvoiceParseResult:
    """Validate a raw invoice payload into an ``Invoice`` or a list of actionable issues."""
    try:
        invoice = Invoice.model_validate(raw)
    except ValidationError as exc:
        issues = _issues_from_error("invoice", exc)
        all_missing = all(i.error_type == "missing" for i in issues)
        status = (
            ReconciliationStatus.INCOMPLETE_DATA
            if all_missing
            else ReconciliationStatus.INVALID_INPUT
        )
        return InvoiceParseResult(invoice=None, issues=issues, status=status)

    issues = _invoice_business_issues(invoice, rules, today)
    if issues:
        return InvoiceParseResult(
            invoice=None, issues=issues, status=ReconciliationStatus.INVALID_INPUT
        )
    return InvoiceParseResult(invoice=invoice, issues=[], status=None)


# ---- Purchase order --------------------------------------------------------------------


def parse_purchase_order(raw: Mapping[str, Any], rules: RulesConfig) -> POParseResult:
    """Validate a raw PO record. The workflow turns any failure into ``PO_INVALID``."""
    try:
        po = PurchaseOrder.model_validate(raw)
    except ValidationError as exc:
        return POParseResult(purchase_order=None, issues=_issues_from_error("purchase_order", exc))
    if po.currency not in rules.currencies:
        issue = _business_issue(
            "purchase_order",
            "/currency",
            "unsupported_currency",
            f"Field 'currency' is invalid: {po.currency} is not a configured currency.",
            po.currency,
        )
        return POParseResult(purchase_order=None, issues=[issue])
    return POParseResult(purchase_order=po, issues=[])


def missing_item_id_lines(invoice: Invoice) -> list[str]:
    """``line_id`` of every invoice line whose ``item_id`` is ``None``."""
    return [line.line_id for line in invoice.line_items if line.item_id is None]
