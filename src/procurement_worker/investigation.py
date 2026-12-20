"""Case-data builder, output contract, validation, Investigator (PRD §32).

The LLM step is advisory only: it receives minimised case data (§32.3), must return an
``InvestigationSummary`` (§32.5) that passes a strict validation pipeline (§32.6), and is
stored only in ``state["investigation"]``, labelled as unverified. ``Investigator.investigate``
never raises: every failure becomes an ``InvestigationStatus`` (§32.7).
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from langgraph.errors import GraphBubbleUp
from pydantic import ValidationError

from procurement_worker.errors import (
    InvalidModelOutputError,
    LLMPermanentError,
    LLMTimeoutError,
    LLMTransientError,
)
from procurement_worker.llm import LLMClient, call_with_retries
from procurement_worker.models import (
    CheckId,
    CheckOutcome,
    FactStatement,
    Hypothesis,
    InvestigationOutcome,
    InvestigationStatus,
    InvestigationSummary,
    Invoice,
    PurchaseOrder,
    ReconciliationResult,
)
from procurement_worker.prompts import (
    INVESTIGATION_PROMPT_VERSION,
    INVESTIGATION_SYSTEM_PROMPT,
    INVESTIGATION_USER_TEMPLATE,
)

if TYPE_CHECKING:
    from procurement_worker.config import RulesConfig, Settings

__all__ = [
    "DECISION_LANGUAGE",
    "FactStatement",
    "Hypothesis",
    "InvestigationSummary",
    "Investigator",
    "build_case_data",
    "parse_and_validate",
    "render_prompt",
]

logger = logging.getLogger(__name__)

OUTPUT_SCHEMA_JSON = json.dumps(InvestigationSummary.model_json_schema(), sort_keys=True)


# ---- §32.3 context minimisation ------------------------------------------------------------


def _str(value: Any) -> str | None:
    return None if value is None else str(value)


def _check_name(check_id: str, scope: str) -> str:
    return check_id if scope == "HEADER" else f"{check_id}:{scope}"


def build_case_data(
    result: ReconciliationResult,
    invoice: Invoice | None,
    po: PurchaseOrder | None,
    rules: RulesConfig,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Return ``(case_data, untrusted_text)``.

    ``case_data`` holds only IDs, PO version, currency, status, passed check names and the
    structured discrepancy fields. Supplier descriptions go ONLY into ``untrusted_text``.
    No dates, raw payloads, reviewer, decision, workflow or audit data.
    """
    lines = {li.line_id: li for li in invoice.line_items} if invoice else {}
    has_tax = any(d.check_id == CheckId.TAX for d in result.discrepancies)
    case: dict[str, Any] = {
        "invoice_id": result.invoice_id or (invoice.invoice_id if invoice else None),
        "supplier_id": invoice.supplier_id if invoice else None,
        "po_id": result.po_id,
        "po_version": result.po_version,
        "currency": result.currency,
        "reconciliation_status": result.status.value,
        "checks_passed": sorted(
            _check_name(c.check_id, c.scope)
            for c in result.checks
            if c.outcome is CheckOutcome.PASS
        ),
    }
    if has_tax and po is not None and po.tax_rate is not None:
        case["tax_rate"] = str(po.tax_rate)
    discrepancies = []
    for d in result.discrepancies:
        entry: dict[str, Any] = {
            "discrepancy_id": d.discrepancy_id,
            "rule_id": d.rule_id,
            "code": d.code.value,
            "severity": d.severity.value,
            "field": d.field,
        }
        if d.scope in lines:
            entry["line_id"] = d.scope
            entry["item_id"] = lines[d.scope].item_id
        entry.update(
            {
                "invoice_value": d.invoice_value,
                "reference_value": d.reference_value,
                "difference": _str(d.difference),
                "amount_impact": _str(d.amount_impact),
                "message": d.message,
            }
        )
        discrepancies.append(entry)
    limit = rules.investigation.max_description_chars
    untrusted = [
        {"line_id": li.line_id, "description": li.description[:limit]}
        for li in (invoice.line_items if invoice else [])
    ]
    return {"case": case, "discrepancies": discrepancies}, untrusted


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2)


def _fence_safe(text: str) -> str:
    """Escape ``<``/``>`` so untrusted text cannot close its delimited block (still valid JSON)."""
    return text.replace("<", "\\u003c").replace(">", "\\u003e")


def render_prompt(
    case_data: Mapping[str, Any], untrusted_text: list[dict[str, str]]
) -> tuple[str, str, str]:
    """Return ``(system, user, input_sha256)`` for the versioned prompt (§32.4)."""
    user = INVESTIGATION_USER_TEMPLATE.format(
        case_data_json=_dump(case_data),
        untrusted_text_json=_fence_safe(_dump(untrusted_text)),
        output_schema_json=OUTPUT_SCHEMA_JSON,
    )
    digest = hashlib.sha256(
        (INVESTIGATION_SYSTEM_PROMPT + "\x00" + user).encode("utf-8")
    ).hexdigest()
    return INVESTIGATION_SYSTEM_PROMPT, user, digest


# ---- §32.6 validation pipeline -------------------------------------------------------------

DECISION_LANGUAGE: tuple[str, ...] = (
    "approve the invoice",
    "approve this invoice",
    "should be approved",
    "reject the invoice",
    "reject this invoice",
    "should be rejected",
    "recommend approval",
    "recommend rejection",
    "safe to pay",
    "should be paid",
    "fraud",
)

_FENCE = re.compile(r"\A\s*```(?:json)?[ \t]*\n(?P<body>.*?)\n?[ \t]*```\s*\Z", re.DOTALL)
_NUMBER = re.compile(r"(?<![\w-])[-+]?\d[\d,]*(?:\.\d+)?%?(?![\w-])")


def _leaves(value: Any) -> Iterator[Any]:
    if isinstance(value, Mapping):
        for v in value.values():
            yield from _leaves(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _leaves(v)
    else:
        yield value


def _as_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, Decimal)):
        return Decimal(value)
    if isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except InvalidOperation:
            return None
        return number if number.is_finite() else None
    return None


def _allowed_numbers(case_data: Mapping[str, Any]) -> set[Decimal]:
    allowed: set[Decimal] = set()
    for leaf in _leaves(case_data):
        number = _as_decimal(leaf)
        if number is not None:
            allowed.update({number, abs(number)})
    rate = _as_decimal(case_data.get("case", {}).get("tax_rate"))
    if rate is not None:
        allowed.add(rate * 100)
    return allowed


def _identifier_strings(case_data: Mapping[str, Any]) -> list[str]:
    """Non-numeric strings from CASE_DATA, longest first (IDs, codes, field paths, messages)."""
    found = {
        leaf
        for leaf in _leaves(case_data)
        if isinstance(leaf, str) and leaf.strip() and _as_decimal(leaf) is None
    }
    return sorted(found, key=len, reverse=True)


def _output_text(summary: InvestigationSummary) -> str:
    return "\n".join(s for s in _leaves(summary.model_dump()) if isinstance(s, str))


def _unwrap(text: str) -> str:
    match = _FENCE.match(text)
    return match.group("body") if match else text


def parse_and_validate(text: str, case_data: Mapping[str, Any]) -> InvestigationSummary:
    """§32.6 steps 1–6, in order. Any failure raises ``InvalidModelOutputError(reason)``."""
    # 1. unwrap one surrounding code fence; nothing else is cleaned up
    body = _unwrap(text)
    # 2. parse
    try:
        obj = json.loads(body, parse_float=Decimal)
    except (json.JSONDecodeError, ValueError):
        raise InvalidModelOutputError("output is not valid JSON") from None
    if not isinstance(obj, dict):
        raise InvalidModelOutputError("output is not a JSON object")
    # 3. schema (extra keys forbidden)
    try:
        summary = InvestigationSummary.model_validate(obj)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first["loc"]) or "root"
        raise InvalidModelOutputError(
            f"schema: {loc}: {first['msg']} ({exc.error_count()} error(s))"
        ) from None
    # 4. references
    known = {d["discrepancy_id"] for d in case_data.get("discrepancies", [])}
    for fact in summary.facts:
        unknown = [i for i in fact.discrepancy_ids if i not in known]
        if unknown:
            raise InvalidModelOutputError(f"unknown discrepancy id {unknown[0]!r}")
    # 5. numeric grounding (heuristic)
    allowed = _allowed_numbers(case_data)
    remaining = _output_text(summary)
    for ident in _identifier_strings(case_data):
        remaining = re.sub(re.escape(ident), " ", remaining, flags=re.IGNORECASE)
    for raw in _NUMBER.findall(remaining):
        number = _as_decimal(raw.replace(",", "").rstrip("%"))
        if number is None or number not in allowed:
            raise InvalidModelOutputError(f"ungrounded number {raw!r}")
    # 6. decision language
    lowered = _output_text(summary).lower()
    for phrase in DECISION_LANGUAGE:
        if phrase in lowered:
            raise InvalidModelOutputError(f"decision language {phrase!r}")
    return summary


# ---- Investigator ------------------------------------------------------------------------------


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:200]}"


class Investigator:
    """Runs the bounded LLM investigation for one case. Never raises (interrupts aside)."""

    def __init__(
        self,
        llm_client: LLMClient,
        settings: Settings,
        rules: RulesConfig,
        clock: Callable[[], datetime],
        *,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.client = llm_client
        self.settings = settings
        self.rules = rules
        self.clock = clock
        self.sleep = sleep
        self.rng = rng

    def _outcome(
        self,
        status: InvestigationStatus,
        *,
        summary: InvestigationSummary | None = None,
        attempts: int = 0,
        latency_ms: int | None = None,
        input_sha256: str | None = None,
        error: str | None = None,
        model: str | None = None,
    ) -> InvestigationOutcome:
        return InvestigationOutcome(
            status=status,
            summary=summary,
            provider=self.client.provider,
            model=model or self.client.model,
            prompt_version=INVESTIGATION_PROMPT_VERSION,
            attempts=attempts,
            latency_ms=latency_ms,
            input_sha256=input_sha256,
            error=error,
        )

    def describe_request(
        self, result: ReconciliationResult, invoice: Invoice | None, po: PurchaseOrder | None
    ) -> dict[str, Any]:
        """Payload for ``investigation_requested`` (no prompt text, no supplier text)."""
        case_data, untrusted = build_case_data(result, invoice, po, self.rules)
        _, _, digest = render_prompt(case_data, untrusted)
        return {
            "provider": self.client.provider,
            "model": self.client.model,
            "prompt_version": INVESTIGATION_PROMPT_VERSION,
            "input_sha256": digest,
            "discrepancy_ids": [d["discrepancy_id"] for d in case_data["discrepancies"]],
        }

    def investigate(
        self, result: ReconciliationResult, invoice: Invoice | None, po: PurchaseOrder | None
    ) -> InvestigationOutcome:
        if not self.settings.investigation_enabled:
            return self._outcome(InvestigationStatus.DISABLED)
        if result.status not in self.rules.investigation.statuses:
            return self._outcome(InvestigationStatus.SKIPPED)
        attempts = 0
        digest: str | None = None
        t0 = time.perf_counter()

        def elapsed() -> int:
            return int((time.perf_counter() - t0) * 1000)

        def count(_n: int, _e: Exception | None, _d: float) -> None:
            nonlocal attempts
            attempts += 1

        try:
            case_data, untrusted = build_case_data(result, invoice, po, self.rules)
            system, user, digest = render_prompt(case_data, untrusted)
            response = call_with_retries(
                lambda: self.client.complete(
                    system=system,
                    user=user,
                    timeout_s=self.settings.llm_timeout_seconds,
                    max_output_tokens=self.settings.llm_max_output_tokens,
                ),
                max_retries=self.settings.llm_max_retries,
                sleep=self.sleep,
                rng=self.rng,
                on_attempt=count,
            )
            summary = parse_and_validate(response.text, case_data)
        except GraphBubbleUp:
            raise
        except LLMTimeoutError as exc:
            status, error = InvestigationStatus.TIMEOUT, _short(exc)
        except (LLMTransientError, LLMPermanentError) as exc:
            if isinstance(exc, LLMPermanentError):
                logger.error("LLM investigation unavailable: %s", type(exc).__name__)
            status, error = InvestigationStatus.UNAVAILABLE, _short(exc)
        except InvalidModelOutputError as exc:
            status, error = InvestigationStatus.INVALID_OUTPUT, f"invalid output: {exc.reason}"
        except Exception as exc:  # never raise from the advisory step
            logger.error("LLM investigation failed unexpectedly: %s", type(exc).__name__)
            status, error = InvestigationStatus.UNAVAILABLE, _short(exc)
        else:
            return self._outcome(
                InvestigationStatus.COMPLETED,
                summary=summary,
                attempts=attempts,
                latency_ms=elapsed(),
                input_sha256=digest,
                model=response.model,
            )
        return self._outcome(
            status,
            attempts=attempts,
            latency_ms=elapsed(),
            input_sha256=digest,
            error=error,
        )
