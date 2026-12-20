"""Pydantic domain models and enums (PRD §27).

All models subclass ``StrictModel`` (extra="forbid", frozen=True). Money and quantities
are ``Decimal`` and floats are rejected (``money.to_decimal``). Identifiers are stripped
and upper-cased by a ``BeforeValidator`` *before* the pattern check (§35 note 11).

This module is pure data: no I/O, no clock, no business rules beyond shape, sign and
uniqueness. It must never import langgraph, llm, db or a provider SDK.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    model_validator,
)

from procurement_worker import money

# ---- Base ----------------------------------------------------------------------------


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def to_jsonable(model: BaseModel) -> dict[str, Any]:
    """JSON-safe dict (Decimal → str, dates → ISO strings, enums → values)."""
    return model.model_dump(mode="json")


# ---- Annotated field types (§27, §35 notes 11-12) -------------------------------------

MAX_DECIMAL_PLACES = 6


def _normalise_identifier(value: object) -> object:
    return value.strip().upper() if isinstance(value, str) else value


def _parse_decimal(value: object, info: ValidationInfo) -> Decimal:
    return money.to_decimal(value, field=info.field_name or "value")


def _max_places(value: Decimal) -> Decimal:
    if money.decimal_places(value) > MAX_DECIMAL_PLACES:
        raise ValueError(f"at most {MAX_DECIMAL_PLACES} decimal places are allowed")
    return value


Identifier = Annotated[
    str,
    BeforeValidator(_normalise_identifier),
    StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Z0-9][A-Z0-9_\-/.]*$"),
]
CurrencyCode = Annotated[
    str,
    BeforeValidator(_normalise_identifier),
    StringConstraints(pattern=r"^[A-Z]{3}$"),
]
Quantity = Annotated[
    Decimal, Field(gt=0), BeforeValidator(_parse_decimal), AfterValidator(_max_places)
]
UnitPrice = Annotated[
    Decimal, Field(ge=0), BeforeValidator(_parse_decimal), AfterValidator(_max_places)
]
Amount = Annotated[
    Decimal, Field(ge=0), BeforeValidator(_parse_decimal), AfterValidator(_max_places)
]


# ---- Enums ---------------------------------------------------------------------------


class ReconciliationStatus(StrEnum):
    MATCHED = "MATCHED"
    DISCREPANCY = "DISCREPANCY"
    INCOMPLETE_DATA = "INCOMPLETE_DATA"
    PO_NOT_FOUND = "PO_NOT_FOUND"
    INVALID_INPUT = "INVALID_INPUT"
    BLOCKED = "BLOCKED"


class WorkflowStatus(StrEnum):
    RECEIVED = "RECEIVED"
    IN_PROGRESS = "IN_PROGRESS"
    AWAITING_REVIEW = "AWAITING_REVIEW"
    AWAITING_INFORMATION = "AWAITING_INFORMATION"
    ACTION_UNKNOWN = "ACTION_UNKNOWN"
    STALLED = "STALLED"
    RECONCILED = "RECONCILED"  # terminal
    ACCEPTED = "ACCEPTED"  # terminal
    REJECTED = "REJECTED"  # terminal
    INVALID = "INVALID"  # terminal
    FAILED = "FAILED"  # terminal

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL


_TERMINAL = frozenset(
    {
        WorkflowStatus.RECONCILED,
        WorkflowStatus.ACCEPTED,
        WorkflowStatus.REJECTED,
        WorkflowStatus.INVALID,
        WorkflowStatus.FAILED,
    }
)

_SEVERITY_RANK = {"INFO": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}


class Severity(StrEnum):
    INFO = "INFO"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @property
    def rank(self) -> int:
        return _SEVERITY_RANK[self.value]


class CheckId(StrEnum):
    SUPPLIER_ID = "SUPPLIER_ID"
    PO_EXISTS = "PO_EXISTS"
    PO_VALID = "PO_VALID"
    PO_REFERENCE = "PO_REFERENCE"
    CURRENCY = "CURRENCY"
    PO_STATUS = "PO_STATUS"
    DUPLICATE_INVOICE = "DUPLICATE_INVOICE"
    REQUIRED_FIELDS = "REQUIRED_FIELDS"
    LINE_MATCH = "LINE_MATCH"
    QUANTITY = "QUANTITY"
    UNIT_PRICE = "UNIT_PRICE"
    LINE_TOTAL = "LINE_TOTAL"
    DESCRIPTION = "DESCRIPTION"
    SUBTOTAL = "SUBTOTAL"
    TAX = "TAX"
    TOTAL = "TOTAL"


class CheckOutcome(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    NOTE = "NOTE"  # informational only (R-13, PO lines not invoiced); never a discrepancy


class DiscrepancyCode(StrEnum):
    SUPPLIER_MISMATCH = "SUPPLIER_MISMATCH"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    PO_NOT_OPEN = "PO_NOT_OPEN"
    DUPLICATE_INVOICE = "DUPLICATE_INVOICE"
    UNMATCHED_LINE = "UNMATCHED_LINE"
    AMBIGUOUS_LINE = "AMBIGUOUS_LINE"
    MISSING_ITEM_ID = "MISSING_ITEM_ID"
    MISSING_FIELD = "MISSING_FIELD"
    QUANTITY_OVER = "QUANTITY_OVER"
    QUANTITY_UNDER = "QUANTITY_UNDER"
    PRICE_HIGHER = "PRICE_HIGHER"
    PRICE_LOWER = "PRICE_LOWER"
    LINE_TOTAL_MISMATCH = "LINE_TOTAL_MISMATCH"
    SUBTOTAL_MISMATCH = "SUBTOTAL_MISMATCH"
    TAX_MISMATCH = "TAX_MISMATCH"
    TAX_UNVERIFIABLE = "TAX_UNVERIFIABLE"
    TOTAL_MISMATCH = "TOTAL_MISMATCH"
    PO_NOT_FOUND = "PO_NOT_FOUND"
    PO_INVALID = "PO_INVALID"


class POStatus(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"


class ApprovalChoice(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    REQUEST_INFORMATION = "REQUEST_INFORMATION"
    CORRECT_DATA = "CORRECT_DATA"


class ApprovalStatus(StrEnum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    INFORMATION_REQUESTED = "INFORMATION_REQUESTED"
    CORRECTED = "CORRECTED"
    VOIDED = "VOIDED"


class ActionType(StrEnum):
    ACCEPT_FOR_PROCESSING = "ACCEPT_FOR_PROCESSING"  # simulated; NOT a payment


class ActionStatus(StrEnum):
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"  # known NOT to have taken effect
    UNKNOWN = "UNKNOWN"


class InvestigationStatus(StrEnum):
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"
    DISABLED = "DISABLED"
    UNAVAILABLE = "UNAVAILABLE"
    TIMEOUT = "TIMEOUT"
    INVALID_OUTPUT = "INVALID_OUTPUT"


# ---- Source records ------------------------------------------------------------------


def _unique_line_ids(lines: list[Any], record: str) -> None:
    seen: set[str] = set()
    for line in lines:
        if line.line_id in seen:
            raise ValueError(f"{record}: duplicate line_id {line.line_id!r}")
        seen.add(line.line_id)


class InvoiceLineItem(StrictModel):
    line_id: Identifier
    item_id: Identifier | None = None
    description: str = Field(min_length=1, max_length=500)
    quantity: Quantity
    unit_price: UnitPrice
    line_total: Amount


class Invoice(StrictModel):
    invoice_id: Identifier
    supplier_id: Identifier
    po_id: Identifier
    currency: CurrencyCode
    invoice_date: date
    line_items: list[InvoiceLineItem] = Field(min_length=1)
    subtotal: Amount
    tax_amount: Amount
    total_amount: Amount

    @model_validator(mode="after")
    def _lines_unique(self) -> Invoice:
        _unique_line_ids(self.line_items, "invoice")
        return self


class PurchaseOrderLineItem(StrictModel):
    line_id: Identifier
    item_id: Identifier | None = None
    description: str = Field(min_length=1, max_length=500)
    quantity_ordered: Quantity
    unit_price: UnitPrice


def _parse_rate(value: object, info: ValidationInfo) -> object:
    return None if value is None else _parse_decimal(value, info)


class PurchaseOrder(StrictModel):
    po_id: Identifier
    supplier_id: Identifier
    currency: CurrencyCode
    line_items: list[PurchaseOrderLineItem] = Field(min_length=1)
    status: POStatus
    version: int = Field(ge=1, strict=True)  # v1.1: int so versions can be ordered
    tax_rate: Annotated[Decimal | None, BeforeValidator(_parse_rate)] = Field(
        default=None, ge=0, le=1
    )  # v1.1: optional, e.g. "0.18"

    @model_validator(mode="after")
    def _lines_unique(self) -> PurchaseOrder:
        _unique_line_ids(self.line_items, "purchase order")
        return self


# ---- Reconciliation ------------------------------------------------------------------


class EvidenceRef(StrictModel):
    source: Literal["invoice", "purchase_order", "computed", "workflow_registry"]
    record_id: str
    record_version: int | None
    pointer: str  # RFC 6901 JSON Pointer, e.g. "/line_items/0/quantity"
    value: str | None  # str(Decimal) for numbers


class FieldComparison(StrictModel):
    check_id: CheckId
    scope: str  # "HEADER" or the invoice line_id
    outcome: CheckOutcome
    invoice_value: str | None
    reference_value: str | None
    difference: Decimal | None
    tolerance: Decimal | None
    evidence: list[EvidenceRef]
    note: str | None = None


class Discrepancy(StrictModel):
    discrepancy_id: str
    rule_id: str  # "R-04"
    check_id: CheckId
    code: DiscrepancyCode
    scope: str
    field: str  # e.g. "line_items[INV-L1].quantity"
    invoice_value: str | None
    reference_value: str | None
    difference: Decimal | None
    amount_impact: Decimal | None
    severity: Severity
    message: str  # from MESSAGE_TEMPLATES (§24.3)
    evidence: list[EvidenceRef]
    requires_human_review: bool
    blocks_approval: bool

    @model_validator(mode="after")
    def _id_matches(self) -> Discrepancy:
        expected = f"{self.check_id}:{self.scope}"
        if self.discrepancy_id != expected:
            raise ValueError(f"discrepancy_id must be {expected!r}, got {self.discrepancy_id!r}")
        return self


class ComparisonOutcome(StrictModel):
    checks: list[FieldComparison]
    discrepancies: list[Discrepancy]


class ReconciliationResult(StrictModel):
    status: ReconciliationStatus
    invoice_id: str | None
    po_id: str | None
    po_version: int | None
    currency: str | None
    checks: list[FieldComparison]
    discrepancies: list[Discrepancy]
    requires_human_review: bool
    summary: str = Field(max_length=600)  # deterministic
    rules_version: str

    @model_validator(mode="after")
    def _review_unless_matched(self) -> ReconciliationResult:
        expected = self.status != ReconciliationStatus.MATCHED
        if self.requires_human_review != expected:
            raise ValueError(
                "requires_human_review must be True unless status is MATCHED "
                f"(status {self.status}, got {self.requires_human_review})"
            )
        return self


class ValidationIssue(StrictModel):
    source: Literal["invoice", "purchase_order"]
    pointer: str  # RFC 6901, e.g. "/line_items/0/quantity"
    error_type: str  # pydantic type ("missing", "decimal_parsing", ...) or business code
    message: str  # actionable: names the field and what is expected
    input_preview: str | None  # <= 80 chars; never the whole payload


class POLookup(StrictModel):
    found: bool
    po_id: str
    raw: dict[str, Any] | None  # raw record; validated later by validate_purchase_order
    source: str | None  # e.g. "data/purchase_orders/po_501.json"
    version: int | None


# ---- LLM investigation (§32) ---------------------------------------------------------


class FactStatement(StrictModel):
    statement: str = Field(min_length=1, max_length=300)
    discrepancy_ids: list[str] = Field(min_length=1, max_length=5)


class Hypothesis(StrictModel):
    statement: str = Field(min_length=1, max_length=300)
    would_be_confirmed_by: str = Field(min_length=1, max_length=200)


class InvestigationSummary(StrictModel):
    """The ONLY shape the LLM may return."""

    summary: str = Field(min_length=1, max_length=600)
    facts: list[FactStatement] = Field(max_length=10)
    hypotheses: list[Hypothesis] = Field(max_length=5)
    questions_for_reviewer: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        max_length=5
    )
    suggested_next_steps: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        max_length=5
    )


AI_LABEL: Final = "AI-generated suggestion — not verified"


class InvestigationOutcome(StrictModel):
    """Owned by the system; stored in state."""

    status: InvestigationStatus
    label: Literal["AI-generated suggestion — not verified"] = AI_LABEL
    summary: InvestigationSummary | None
    provider: str
    model: str | None
    prompt_version: str
    attempts: int
    latency_ms: int | None
    input_sha256: str | None
    error: str | None  # short, secret-free


# ---- Human approval (§30) ------------------------------------------------------------


class ProposedAction(StrictModel):
    action_type: ActionType | None  # None when nothing may be executed for this case
    requires_approval: bool
    recommendation: str  # deterministic template (§30.3)


class DataCorrection(StrictModel):
    field: str  # "supplier_id" | "po_id" | "line_items[<LINE_ID>].item_id"
    new_value: str


class DecisionInput(StrictModel):
    """What a reviewer submits."""

    reviewer_id: str
    decision: ApprovalChoice
    reason: str = Field(max_length=2000)  # min length: rules.review.reason_min_length
    corrections: list[DataCorrection] = Field(default_factory=list)
    review_cycle: int = Field(ge=1)


class ApprovalDecision(StrictModel):
    """What the system records (server-stamped)."""

    decision_id: str  # uuid4 generated by the server
    workflow_id: str
    review_cycle: int
    reviewer_id: str
    decision: ApprovalChoice
    reason: str
    corrections: list[DataCorrection]
    created_at: datetime  # server clock, UTC; never taken from the client


class InformationProvided(StrictModel):
    actor_id: str
    note: str = Field(min_length=3, max_length=2000)
    provided_at: datetime


# ---- Execution (§31) -----------------------------------------------------------------


ExecutionOutcomeName = Literal[
    "EXECUTED", "DUPLICATE_PREVENTED", "UNKNOWN", "FAILED", "STALE_EVIDENCE", "GUARD_VIOLATION"
]


class ExecutionResult(StrictModel):
    outcome: ExecutionOutcomeName
    action_id: str | None
    action_type: ActionType | None
    idempotency_key: str | None
    status: ActionStatus | None  # actions-table status when an action row exists
    external_ref: str | None
    attempts: int
    error: str | None


class WorkflowError(StrictModel):
    code: str  # INVALID_INPUT | APPROVAL_GUARD_VIOLATION | MAX_REVIEW_CYCLES | ACTION_FAILED
    message: str
    node: str
    retryable: bool
