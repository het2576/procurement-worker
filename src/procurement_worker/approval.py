"""Reviewer policy, decision validation, corrections, review packet (PRD §30).

Everything here is deterministic: the worker "recommends a next step with supporting
evidence" without an LLM (§30.3). Approval is a real execution boundary: the decision
matrix (§30.2) is enforced here and re-checked by the execution guard (§31.3).
"""

from __future__ import annotations

import copy
import re
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter, ValidationError

from procurement_worker.errors import DecisionRejectedError
from procurement_worker.models import (
    AI_LABEL,
    ActionType,
    ApprovalChoice,
    ApprovalDecision,
    DataCorrection,
    DecisionInput,
    Discrepancy,
    DiscrepancyCode,
    Identifier,
    InformationProvided,
    ProposedAction,
    ReconciliationResult,
    ReconciliationStatus,
)
from procurement_worker.reconciliation import ordered_discrepancies

if TYPE_CHECKING:
    from procurement_worker.config import Reviewer, ReviewerRegistry, RulesConfig
    from procurement_worker.state import WorkflowState

REVIEW_REQUIRED = "REVIEW_REQUIRED"
NOT_A_PAYMENT = "Approving accepts the invoice for further processing; it is not a payment."

# ---- §30.3 recommendation templates --------------------------------------------------

_ARITHMETIC = (
    "The invoice arithmetic is inconsistent; request a corrected invoice unless the difference "
    "is explained."
)

RECOMMENDATIONS: dict[DiscrepancyCode, str] = {
    DiscrepancyCode.QUANTITY_OVER: (
        "Confirm with the requester or warehouse whether {abs_difference} additional units were "
        "received and authorised before approving; otherwise reject or request information."
    ),
    DiscrepancyCode.QUANTITY_UNDER: (
        "Check whether this is a partial invoice; approve only if partial invoicing is expected "
        "for this PO."
    ),
    DiscrepancyCode.PRICE_HIGHER: (
        "Confirm the agreed unit price; a price increase normally needs a PO amendment before "
        "approval."
    ),
    DiscrepancyCode.PRICE_LOWER: (
        "Confirm the lower price is intended (for example a discount) before approving."
    ),
    DiscrepancyCode.LINE_TOTAL_MISMATCH: _ARITHMETIC,
    DiscrepancyCode.SUBTOTAL_MISMATCH: _ARITHMETIC,
    DiscrepancyCode.TOTAL_MISMATCH: _ARITHMETIC,
    DiscrepancyCode.TAX_MISMATCH: (
        "Confirm the tax treatment with finance; the system does not determine tax law."
    ),
    DiscrepancyCode.TAX_UNVERIFIABLE: (
        "The PO has no tax rate, so the charged tax cannot be verified; confirm with finance "
        "before approving."
    ),
    DiscrepancyCode.SUPPLIER_MISMATCH: (
        "The invoice supplier does not match the PO. Reject, or (supervisor) correct the "
        "supplier ID if this is a data-entry error."
    ),
    DiscrepancyCode.CURRENCY_MISMATCH: (
        "Currencies differ; the invoice cannot be accepted against this PO. Reject or request a "
        "corrected invoice."
    ),
    DiscrepancyCode.PO_NOT_OPEN: (
        "The PO is not open. Reject, or request information if the PO should be reopened."
    ),
    DiscrepancyCode.DUPLICATE_INVOICE: (
        "Another workflow already has this supplier and invoice number. Check for double "
        "billing and reject the duplicate."
    ),
    DiscrepancyCode.UNMATCHED_LINE: (
        "The invoice bills an item that is not on the PO. Request a PO amendment or reject."
    ),
    DiscrepancyCode.AMBIGUOUS_LINE: (
        "The item appears more than once, so lines cannot be matched safely. Request "
        "clarification or reject."
    ),
    DiscrepancyCode.MISSING_ITEM_ID: (
        "A line has no item ID. A supervisor may correct the item ID if it is known; otherwise "
        "request information."
    ),
    DiscrepancyCode.MISSING_FIELD: (
        "Required data is missing. A supervisor may correct identifier fields; otherwise "
        "request a complete invoice."
    ),
    DiscrepancyCode.PO_NOT_FOUND: (
        "No PO matches this reference. A supervisor may correct the PO reference if it is a "
        "typo; otherwise request information or reject."
    ),
    DiscrepancyCode.PO_INVALID: (
        "The PO record is invalid and cannot be used. Ask for the PO to be fixed at the source, "
        "then provide information to re-run."
    ),
}

# Codes whose template proposes ACCEPT_FOR_PROCESSING (§30.3).
ACCEPTABLE_CODES = frozenset(
    {
        DiscrepancyCode.QUANTITY_OVER,
        DiscrepancyCode.QUANTITY_UNDER,
        DiscrepancyCode.PRICE_HIGHER,
        DiscrepancyCode.PRICE_LOWER,
        DiscrepancyCode.LINE_TOTAL_MISMATCH,
        DiscrepancyCode.SUBTOTAL_MISMATCH,
        DiscrepancyCode.TOTAL_MISMATCH,
        DiscrepancyCode.TAX_MISMATCH,
        DiscrepancyCode.TAX_UNVERIFIABLE,
    }
)


# ---- §30.2 decision matrix -------------------------------------------------------------


def allowed_decisions(
    status: ReconciliationStatus, rules: RulesConfig
) -> dict[ApprovalChoice, list[str]]:
    """Decision → roles allowed to take it, for a case in ``status`` (§30.2).

    ``APPROVE`` is only offered for ``review.approvable_statuses``. ``MATCHED`` and
    ``INVALID_INPUT`` never reach review, so they allow nothing.
    """
    if status in (ReconciliationStatus.MATCHED, ReconciliationStatus.INVALID_INPUT):
        return {}
    out: dict[ApprovalChoice, list[str]] = {}
    for choice in ApprovalChoice:
        if choice is ApprovalChoice.APPROVE and status not in rules.review.approvable_statuses:
            continue
        roles = [role for role, perms in rules.review.permissions.items() if choice in perms]
        if roles:
            out[choice] = roles
    return out


# ---- Proposed action ---------------------------------------------------------------------


def _explaining(result: ReconciliationResult, rules: RulesConfig) -> list[Discrepancy]:
    """Discrepancies that explain the status (so the template fits what may be decided)."""
    discs = list(result.discrepancies)
    if result.status is ReconciliationStatus.BLOCKED:
        wanted = set(rules.classification.blocking_codes)
    elif result.status is ReconciliationStatus.INCOMPLETE_DATA:
        wanted = set(rules.classification.incomplete_codes)
    elif result.status is ReconciliationStatus.PO_NOT_FOUND:
        wanted = {DiscrepancyCode.PO_NOT_FOUND}
    else:
        wanted = set()
    if wanted:
        explaining = [d for d in discs if d.code in wanted]
        if explaining:
            return explaining
    return discs


def top_discrepancy(result: ReconciliationResult, rules: RulesConfig) -> Discrepancy | None:
    ordered = ordered_discrepancies(_explaining(result, rules))
    return ordered[0] if ordered else None


def proposed_action_for(result: ReconciliationResult, rules: RulesConfig) -> ProposedAction:
    """Deterministic recommendation from the top discrepancy (§30.3)."""
    top = top_discrepancy(result, rules)
    if top is None:
        return ProposedAction(
            action_type=None,
            requires_approval=False,
            recommendation="No discrepancies were found; no action needs approval.",
        )
    abs_difference = abs(top.difference) if top.difference is not None else Decimal("0")
    recommendation = RECOMMENDATIONS[top.code].format(abs_difference=abs_difference)
    approvable = result.status in rules.review.approvable_statuses and top.code in ACCEPTABLE_CODES
    return ProposedAction(
        action_type=ActionType.ACCEPT_FOR_PROCESSING if approvable else None,
        requires_approval=approvable,
        recommendation=recommendation,
    )


# ---- §30.4 review packet ------------------------------------------------------------------


def _raw_str(raw: Mapping[str, Any] | None, key: str) -> str | None:
    if not raw:
        return None
    value = raw.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text.upper() if key != "total_amount" else text


def build_review_packet(state: WorkflowState, rules: RulesConfig) -> dict[str, Any]:
    """The JSON-safe interrupt payload shown to reviewers (API and CLI)."""
    result = state.get("reconciliation_result")
    if result is None:
        raise ValueError("build_review_packet requires a reconciliation_result")
    invoice = state.get("invoice")
    raw = state.get("raw_invoice")
    investigation = state.get("investigation")
    proposed = state.get("proposed_action") or proposed_action_for(result, rules)
    case = {
        "invoice_id": invoice.invoice_id
        if invoice
        else (result.invoice_id or _raw_str(raw, "invoice_id")),
        "invoice_version": state.get("invoice_version", 1),
        "supplier_id": invoice.supplier_id if invoice else _raw_str(raw, "supplier_id"),
        "po_id": result.po_id if result.po_id else (invoice.po_id if invoice else None),
        "po_version": result.po_version,
        "currency": invoice.currency if invoice else (result.currency or _raw_str(raw, "currency")),
        "invoice_total": (str(invoice.total_amount) if invoice else _raw_str(raw, "total_amount")),
    }
    return {
        "type": REVIEW_REQUIRED,
        "workflow_id": state.get("workflow_id"),
        "review_cycle": state.get("review_cycles", 0),
        "case": case,
        "reconciliation_status": result.status.value,
        "summary": result.summary,
        "discrepancies": [
            d.model_dump(mode="json") for d in ordered_discrepancies(result.discrepancies)
        ],
        "investigation": investigation.model_dump(mode="json") if investigation else None,
        "proposed_action": proposed.model_dump(mode="json"),
        "allowed_decisions": {
            choice.value: roles for choice, roles in allowed_decisions(result.status, rules).items()
        },
        "instructions": (
            f"A reason of at least {rules.review.reason_min_length} characters is required for "
            f"every decision. {NOT_A_PAYMENT}"
        ),
        "error": None,
    }


# ---- Golden text rendering --------------------------------------------------------------


def _severity_counts(discrepancies: Sequence[Mapping[str, Any]]) -> str:
    counts: dict[str, int] = defaultdict(int)
    for d in discrepancies:
        counts[str(d["severity"])] += 1
    return ", ".join(
        f"{sev}: {counts[sev]}"
        for sev in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
        if counts.get(sev)
    )


def _evidence_line(ev: Mapping[str, Any]) -> str:
    version = f" v{ev['record_version']}" if ev.get("record_version") is not None else ""
    value = ev.get("value")
    shown = "(not shown)" if value is None else value
    return f"{ev['source']} {ev['record_id']}{version} {ev['pointer']} = {shown}"


def render_investigation_lines(inv: Mapping[str, Any] | None) -> list[str]:
    if inv is None:
        return [f"{AI_LABEL}: none (investigation DISABLED)"]
    summary = inv.get("summary")
    if not summary:
        return [f"{AI_LABEL}: none (investigation {inv.get('status')})"]
    lines = [f"{AI_LABEL} ({inv.get('prompt_version')}, {inv.get('status')})"]
    lines.append(f"  Summary: {summary['summary']}")
    lines.append("  Facts:")
    for fact in summary.get("facts", []):
        lines.append(f"    - {fact['statement']} [{', '.join(fact['discrepancy_ids'])}]")
    lines.append("  Hypotheses (unverified):")
    for hyp in summary.get("hypotheses", []):
        lines.append(
            f"    - {hyp['statement']} — would be confirmed by: {hyp['would_be_confirmed_by']}"
        )
    lines.append("  Questions for the reviewer:")
    for q in summary.get("questions_for_reviewer", []):
        lines.append(f"    - {q}")
    lines.append("  Suggested next steps:")
    for step in summary.get("suggested_next_steps", []):
        lines.append(f"    - {step}")
    return lines


def render_review_packet_text(packet: Mapping[str, Any]) -> str:
    """Render the review packet as the §30.4 golden text."""
    case = packet["case"]
    discs = packet["discrepancies"]
    po_version = case.get("po_version")
    po_part = f"PO {case.get('po_id') or '-'}" + (
        f" (version {po_version})" if po_version is not None else " (no PO record)"
    )
    noun = "discrepancy" if len(discs) == 1 else "discrepancies"
    counts = _severity_counts(discs)
    lines = [
        f"REVIEW REQUIRED — workflow {packet['workflow_id']} — review cycle "
        f"{packet['review_cycle']}",
        f"Invoice {case.get('invoice_id') or '-'} | Supplier {case.get('supplier_id') or '-'} | "
        f"{po_part} | Currency {case.get('currency') or '-'} | "
        f"Invoice total {case.get('invoice_total') or '-'}",
        f"Reconciliation status: {packet['reconciliation_status']} — {len(discs)} {noun}"
        + (f" ({counts})" if counts else ""),
    ]
    error = packet.get("error")
    if error:
        lines.append(f"Last submission refused: [{error.get('code')}] {error.get('message')}")
    lines.append("")
    lines.append("Discrepancies")
    for n, d in enumerate(discs, start=1):
        lines.append(f"  {n}. [{d['severity']}] {d['discrepancy_id']} — {d['rule_id']} {d['code']}")
        lines.append(f"     {d['message']}")
        evidence = d.get("evidence") or []
        for k, ev in enumerate(evidence):
            prefix = "     Evidence: " if k == 0 else " " * 15
            lines.append(prefix + _evidence_line(ev))
    lines.append("")
    lines.extend(render_investigation_lines(packet.get("investigation")))
    lines.append("")
    proposed = packet["proposed_action"]
    if proposed.get("action_type"):
        lines.append(
            f"Proposed action: {proposed['action_type']} (requires approval; this is not a payment)"
        )
    else:
        lines.append("Proposed action: none (no action may be executed for this case)")
    lines.append(f"Recommendation: {proposed['recommendation']}")
    lines.append("")
    lines.append("Allowed decisions:")
    for choice, roles in packet["allowed_decisions"].items():
        lines.append(f"  {choice:<21}{', '.join(roles)}")
    instructions = str(packet.get("instructions", ""))
    lines.append(instructions.split(". ")[0].rstrip(".") + ".")
    return "\n".join(lines) + "\n"


# ---- §30.5 decision validation ----------------------------------------------------------

_IDENTIFIER: TypeAdapter[str] = TypeAdapter(Identifier)


def _schema_message(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:3]:
        loc = ".".join(str(p) for p in err["loc"]) or "body"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def check_actor(actor_id: str, registry: ReviewerRegistry) -> Reviewer:
    """Rows 4–5 of §30.5: no system or operator identities; active registered reviewers only."""
    if actor_id.strip().lower().startswith("system") or registry.is_operator(actor_id):
        raise DecisionRejectedError(
            "IMPERSONATION", f"{actor_id!r} is not a reviewer identity and cannot decide a case"
        )
    reviewer = registry.get_reviewer(actor_id)
    if reviewer is None or not reviewer.active:
        raise DecisionRejectedError(
            "UNKNOWN_REVIEWER", f"{actor_id!r} is not an active registered reviewer"
        )
    return reviewer


def _field_patterns(rules: RulesConfig) -> list[tuple[str, re.Pattern[str]]]:
    """``correctable_fields`` as regexes; ``[*]`` captures a line id."""
    out = []
    for name in rules.review.correctable_fields:
        pattern = re.escape(name).replace(re.escape("[*]"), r"\[([^\[\]]+)\]")
        out.append((name, re.compile(f"^{pattern}$")))
    return out


@dataclass(frozen=True)
class _Target:
    """Where a correction lands in the raw invoice."""

    field: str  # the correction's field string
    key: str  # "supplier_id" | "po_id" | "item_id"
    line_id: str | None  # normalised line id for line fields


def _target(correction: DataCorrection, rules: RulesConfig) -> _Target:
    for name, pattern in _field_patterns(rules):
        m = pattern.match(correction.field.strip())
        if m is None:
            continue
        key = name.rsplit(".", 1)[-1]
        line_id = m.group(1).strip().upper() if m.groups() else None
        if line_id is not None and not line_id:
            break
        return _Target(field=correction.field.strip(), key=key, line_id=line_id)
    raise DecisionRejectedError(
        "BAD_CORRECTION",
        f"field {correction.field!r} is not correctable; allowed: "
        f"{', '.join(rules.review.correctable_fields)} (amounts and quantities never are)",
    )


def _norm(value: Any) -> str | None:
    return None if value is None else str(value).strip().upper()


def _find_line(raw: Mapping[str, Any], line_id: str) -> dict[str, Any]:
    lines = raw.get("line_items")
    matches = (
        [li for li in lines if isinstance(li, dict) and _norm(li.get("line_id")) == line_id]
        if isinstance(lines, list)
        else []
    )
    if len(matches) != 1:
        problem = "unknown" if not matches else "ambiguous"
        raise DecisionRejectedError("BAD_CORRECTION", f"{problem} invoice line {line_id!r}")
    return matches[0]


def _current_value(raw: Mapping[str, Any], target: _Target) -> str | None:
    holder: Mapping[str, Any] = raw if target.line_id is None else _find_line(raw, target.line_id)
    return _norm(holder.get(target.key))


def _check_corrections(
    inp: DecisionInput, rules: RulesConfig, current_invoice: Mapping[str, Any] | None
) -> None:
    if inp.decision is not ApprovalChoice.CORRECT_DATA:
        if inp.corrections:
            raise DecisionRejectedError(
                "BAD_CORRECTION",
                f"corrections are only accepted with CORRECT_DATA, not {inp.decision}",
            )
        return
    if not inp.corrections:
        raise DecisionRejectedError("BAD_CORRECTION", "CORRECT_DATA needs at least one correction")
    seen: set[tuple[str, str | None]] = set()
    for correction in inp.corrections:
        target = _target(correction, rules)
        if (target.key, target.line_id) in seen:
            raise DecisionRejectedError(
                "BAD_CORRECTION", f"field {correction.field!r} is corrected more than once"
            )
        seen.add((target.key, target.line_id))
        try:
            new_value = _IDENTIFIER.validate_python(correction.new_value)
        except ValidationError:
            raise DecisionRejectedError(
                "BAD_CORRECTION",
                f"{correction.field}: {correction.new_value!r} is not a valid identifier",
            ) from None
        if current_invoice is not None and _current_value(current_invoice, target) == new_value:
            raise DecisionRejectedError(
                "BAD_CORRECTION", f"{correction.field}: value {new_value!r} is unchanged"
            )


def validate_decision(
    raw: Mapping[str, Any] | DecisionInput,
    *,
    packet: Mapping[str, Any],
    registry: ReviewerRegistry,
    rules: RulesConfig,
    workflow_id: str,
    now: datetime,
    current_invoice: Mapping[str, Any] | None = None,
) -> ApprovalDecision:
    """Validate a submission against the pending review packet (§30.5, in order).

    ``NOT_AWAITING`` is the service's check. ``current_invoice`` (the raw invoice under review)
    lets corrections be checked for unknown lines and unchanged values before the graph resumes.
    The decision id and timestamp are always the server's.
    """
    try:
        inp = raw if isinstance(raw, DecisionInput) else DecisionInput.model_validate(raw)
    except ValidationError as exc:
        raise DecisionRejectedError("SCHEMA", _schema_message(exc)) from None
    if inp.review_cycle != packet.get("review_cycle"):
        raise DecisionRejectedError(
            "STALE_CYCLE",
            f"decision is for review cycle {inp.review_cycle}; the pending cycle is "
            f"{packet.get('review_cycle')}",
        )
    reviewer = check_actor(inp.reviewer_id, registry)
    status = ReconciliationStatus(packet["reconciliation_status"])
    allowed = allowed_decisions(status, rules)
    if inp.decision not in allowed:
        raise DecisionRejectedError(
            "NOT_ALLOWED", f"{inp.decision} is not allowed for a {status} case"
        )
    if reviewer.role not in allowed[inp.decision]:
        raise DecisionRejectedError("NO_PERMISSION", f"role {reviewer.role} may not {inp.decision}")
    if len(inp.reason.strip()) < rules.review.reason_min_length:
        raise DecisionRejectedError(
            "REASON_REQUIRED",
            f"a reason of at least {rules.review.reason_min_length} characters is required",
        )
    _check_corrections(inp, rules, current_invoice)
    return ApprovalDecision(
        decision_id=str(uuid.uuid4()),
        workflow_id=workflow_id,
        review_cycle=inp.review_cycle,
        reviewer_id=reviewer.id,
        decision=inp.decision,
        reason=inp.reason.strip(),
        corrections=inp.corrections,
        created_at=now,
    )


def apply_corrections(
    raw_invoice: Mapping[str, Any], corrections: Sequence[DataCorrection], rules: RulesConfig
) -> dict[str, Any]:
    """Return a NEW deep-copied invoice with allowlisted identifier corrections applied.

    Amounts and quantities are never touched (they are not correctable fields).
    """
    out: dict[str, Any] = copy.deepcopy(dict(raw_invoice))
    for correction in corrections:
        target = _target(correction, rules)
        try:
            value = _IDENTIFIER.validate_python(correction.new_value)
        except ValidationError:
            raise DecisionRejectedError(
                "BAD_CORRECTION",
                f"{correction.field}: {correction.new_value!r} is not a valid identifier",
            ) from None
        holder = out if target.line_id is None else _find_line(out, target.line_id)
        holder[target.key] = value
    return out


def validate_information(
    raw: Mapping[str, Any], *, registry: ReviewerRegistry, now: datetime
) -> InformationProvided:
    """Validate information provided for an ``AWAITING_INFORMATION`` case."""
    actor_id = raw.get("actor_id")
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise DecisionRejectedError("SCHEMA", "actor_id: a reviewer id is required")
    reviewer = check_actor(actor_id.strip(), registry)
    note = raw.get("note")
    try:
        return InformationProvided(
            actor_id=reviewer.id,
            note=note.strip() if isinstance(note, str) else note,  # type: ignore[arg-type]
            provided_at=now,
        )
    except ValidationError as exc:
        raise DecisionRejectedError("SCHEMA", _schema_message(exc)) from None


def describe_corrections(
    raw_invoice: Mapping[str, Any], corrections: Sequence[DataCorrection], rules: RulesConfig
) -> list[dict[str, str | None]]:
    """``[{field, before, after}]`` for the ``invoice_corrected`` event (identifiers only)."""
    out: list[dict[str, str | None]] = []
    for correction in corrections:
        target = _target(correction, rules)
        out.append(
            {
                "field": target.field,
                "before": _current_value(raw_invoice, target),
                "after": _IDENTIFIER.validate_python(correction.new_value),
            }
        )
    return out


def decision_input_of(decision: ApprovalDecision) -> DecisionInput:
    """The reviewer-submitted part of a recorded decision (for re-validation in the graph)."""
    return DecisionInput(
        reviewer_id=decision.reviewer_id,
        decision=decision.decision,
        reason=decision.reason,
        corrections=list(decision.corrections),
        review_cycle=decision.review_cycle,
    )
