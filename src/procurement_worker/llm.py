"""LLM client protocol, retries, fake + provider adapters (PRD §32.2).

Core modules never import a provider SDK: the real adapters import theirs lazily inside
``__init__`` (extra ``llm``). We own retries, so SDK clients are built with
``max_retries=0``. Error messages carry the exception class and HTTP status only — never
the API key, the prompt or the response body.
"""

from __future__ import annotations

import copy
import json
import logging
import random
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Protocol

from procurement_worker.errors import (
    ConfigError,
    LLMPermanentError,
    LLMTimeoutError,
    LLMTransientError,
)

if TYPE_CHECKING:
    from pydantic import SecretStr

    from procurement_worker.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LLMResponse:
    text: str
    model: str
    latency_ms: int
    input_tokens: int | None = None
    output_tokens: int | None = None
    request_id: str | None = None


class LLMClient(Protocol):
    provider: str
    model: str

    def complete(
        self, *, system: str, user: str, timeout_s: float, max_output_tokens: int
    ) -> LLMResponse: ...


# ---- Retries -------------------------------------------------------------------------------

OnAttempt = Callable[[int, Exception | None, float], None]


def call_with_retries(
    fn: Callable[[], LLMResponse],
    *,
    max_retries: int,
    base_delay_s: float = 0.5,
    max_delay_s: float = 4.0,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
    on_attempt: OnAttempt | None = None,
) -> LLMResponse:
    """Retry ONLY ``LLMTransientError``, with full-jitter exponential backoff.

    Timeouts are not retried (the time budget is spent); permanent errors never are.
    ``on_attempt(attempt_no, error_or_None, delay)`` is called on every attempt.
    """
    rng = rng or random.Random()
    notify: OnAttempt = on_attempt or (lambda _n, _e, _d: None)
    attempt = 0
    while True:
        try:
            response = fn()
        except LLMTransientError as exc:
            if attempt >= max_retries:
                notify(attempt + 1, exc, 0.0)
                logger.info(
                    "llm attempt %d failed (%s); giving up", attempt + 1, type(exc).__name__
                )
                raise
            delay = rng.uniform(0, min(max_delay_s, base_delay_s * 2**attempt))
            notify(attempt + 1, exc, delay)
            logger.info(
                "llm attempt %d failed (%s); retrying in %.2fs",
                attempt + 1,
                type(exc).__name__,
                delay,
            )
            sleep(delay)
            attempt += 1
            continue
        except (LLMTimeoutError, LLMPermanentError) as exc:
            notify(attempt + 1, exc, 0.0)
            logger.info("llm attempt %d failed (%s); not retried", attempt + 1, type(exc).__name__)
            raise
        notify(attempt + 1, None, 0.0)
        return response


# ---- Fake client ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Respond:
    text: str


@dataclass(frozen=True)
class Timeout:
    pass


@dataclass(frozen=True)
class Transient:
    msg: str = "simulated transient LLM failure"


@dataclass(frozen=True)
class Permanent:
    msg: str = "simulated permanent LLM failure"


Step = Respond | Timeout | Transient | Permanent


@dataclass(frozen=True)
class FakeCall:
    system: str
    user: str
    timeout_s: float
    max_output_tokens: int


@dataclass
class FakeLLMClient:
    """Scripted test double. Pops steps in order; the last step repeats. No network."""

    script: Sequence[Step]
    provider: str = "fake"
    model: str = "fake-script"
    calls: list[FakeCall] = field(default_factory=list)
    _index: int = 0

    def __post_init__(self) -> None:
        if not self.script:
            raise ValueError("FakeLLMClient needs at least one step")

    def complete(
        self, *, system: str, user: str, timeout_s: float, max_output_tokens: int
    ) -> LLMResponse:
        self.calls.append(FakeCall(system, user, timeout_s, max_output_tokens))
        step = self.script[min(self._index, len(self.script) - 1)]
        self._index += 1
        if isinstance(step, Timeout):
            raise LLMTimeoutError(f"fake LLM timed out after {timeout_s}s")
        if isinstance(step, Transient):
            raise LLMTransientError(step.msg)
        if isinstance(step, Permanent):
            raise LLMPermanentError(step.msg)
        return LLMResponse(
            text=step.text,
            model=self.model,
            latency_ms=0,
            input_tokens=len(system) + len(user),
            output_tokens=len(step.text),
        )


# ---- Provider adapters -----------------------------------------------------------------------


def _map_sdk_error(sdk: Any, exc: Exception, provider: str) -> Exception:
    """§32.2 mapping. ``APITimeoutError`` FIRST: it subclasses ``APIConnectionError``."""
    name = type(exc).__name__
    status = getattr(exc, "status_code", None)
    detail = f"{provider}: {name}" + (f" (HTTP {status})" if status is not None else "")
    if isinstance(exc, sdk.APITimeoutError):
        return LLMTimeoutError(detail)
    if isinstance(exc, (sdk.RateLimitError, sdk.InternalServerError, sdk.APIConnectionError)):
        return LLMTransientError(detail)
    if isinstance(exc, sdk.APIStatusError):
        if status is not None and status >= 500:
            return LLMTransientError(detail)
        return LLMPermanentError(detail)  # AuthenticationError, BadRequestError, other 4xx
    return LLMPermanentError(detail)


def _require_sdk(module: str, provider: str) -> Any:
    try:
        return __import__(module)
    except ImportError:
        raise ConfigError(
            f"PW_LLM_PROVIDER={provider} needs the '{module}' package: uv sync --extra llm"
        ) from None


class AnthropicLLMClient:
    """Anthropic Messages API. JSON is requested by the prompt (§32.4); output is validated."""

    provider = "anthropic"

    def __init__(self, *, api_key: str, model: str, timeout_s: float) -> None:
        self._sdk = _require_sdk("anthropic", self.provider)
        self.model = model
        self.timeout_s = timeout_s
        self._client = self._sdk.Anthropic(api_key=api_key, timeout=timeout_s, max_retries=0)

    def __repr__(self) -> str:
        return f"AnthropicLLMClient(model={self.model!r})"

    def complete(
        self, *, system: str, user: str, timeout_s: float, max_output_tokens: int
    ) -> LLMResponse:
        t0 = time.perf_counter()
        try:
            # This SDK version's Messages API takes no ``temperature``.
            message = self._client.messages.create(
                model=self.model,
                max_tokens=max_output_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                timeout=timeout_s,
            )
        except self._sdk.AnthropicError as exc:
            raise _map_sdk_error(self._sdk, exc, self.provider) from None
        text = "".join(
            getattr(block, "text", "")
            for block in message.content
            if getattr(block, "type", None) == "text"
        )
        usage = getattr(message, "usage", None)
        return LLMResponse(
            text=text,
            model=getattr(message, "model", None) or self.model,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            input_tokens=getattr(usage, "input_tokens", None),
            output_tokens=getattr(usage, "output_tokens", None),
            request_id=getattr(message, "_request_id", None) or getattr(message, "id", None),
        )


class OpenAICompatibleLLMClient:
    """Any OpenAI-compatible Chat Completions server (OpenAI, Gemini's endpoint, Ollama…)."""

    provider = "openai_compatible"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        timeout_s: float,
        api_key: str | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        self._sdk = _require_sdk("openai", self.provider)
        self.model = model
        self.base_url = base_url
        self.timeout_s = timeout_s
        # Thinking models count hidden reasoning against max_tokens; a low effort keeps the
        # JSON answer from being cut off. None sends no parameter (the server's default).
        self.reasoning_effort = reasoning_effort
        # Local servers need no key; pass a placeholder so the SDK never reads OPENAI_API_KEY.
        self._client = self._sdk.OpenAI(
            api_key=api_key or "not-needed",
            base_url=base_url,
            timeout=timeout_s,
            max_retries=0,
        )

    def __repr__(self) -> str:
        return (
            f"OpenAICompatibleLLMClient(model={self.model!r}, base_url={self.base_url!r}, "
            f"reasoning_effort={self.reasoning_effort!r})"
        )

    def complete(
        self, *, system: str, user: str, timeout_s: float, max_output_tokens: int
    ) -> LLMResponse:
        t0 = time.perf_counter()
        extra: dict[str, Any] = {}
        if self.reasoning_effort is not None:
            extra["reasoning_effort"] = self.reasoning_effort
        try:
            completion = self._client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                response_format={"type": "json_object"},
                temperature=0,
                max_tokens=max_output_tokens,
                timeout=timeout_s,
                **extra,
            )
        except self._sdk.OpenAIError as exc:
            raise _map_sdk_error(self._sdk, exc, self.provider) from None
        choices = getattr(completion, "choices", None) or []
        text = (choices[0].message.content or "") if choices else ""
        usage = getattr(completion, "usage", None)
        return LLMResponse(
            text=text,
            model=getattr(completion, "model", None) or self.model,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            input_tokens=getattr(usage, "prompt_tokens", None),
            output_tokens=getattr(usage, "completion_tokens", None),
            request_id=getattr(completion, "_request_id", None) or getattr(completion, "id", None),
        )


# ---- Offline template client (default provider "fake") ---------------------------------------

_CASE_DATA = re.compile(r"<case_data>\s*(?P<json>.*?)\s*</case_data>", re.DOTALL)

_HYPOTHESES: dict[str, tuple[str, str]] = {
    "QUANTITY": (
        "The delivered or invoiced quantity may differ from what was ordered.",
        "A goods received note or a PO amendment.",
    ),
    "UNIT_PRICE": (
        "The agreed price may have changed without the PO record being amended.",
        "The current price agreement or a PO amendment.",
    ),
    "TAX": (
        "The tax may have been calculated on a different basis than the PO expects.",
        "The tax calculation on the supplier's invoice.",
    ),
    "SUPPLIER_ID": (
        "The invoice may have been sent by, or attributed to, a different supplier.",
        "The supplier master data and the invoice header.",
    ),
    "PO_STATUS": (
        "The PO may have been closed or cancelled before this invoice arrived.",
        "The PO history in the purchasing system.",
    ),
    "DUPLICATE_INVOICE": (
        "The same invoice may have been submitted more than once.",
        "The earlier workflow for the same supplier and invoice number.",
    ),
}
_DEFAULT_HYPOTHESIS = (
    "The difference may come from a data-entry error on the invoice or the PO.",
    "A corrected document or written confirmation from the supplier.",
)


def _template_summary(case_data: dict[str, Any]) -> dict[str, Any]:
    """A valid, grounded InvestigationSummary built only from CASE_DATA (no new numbers)."""
    case = case_data.get("case", {})
    discrepancies = case_data.get("discrepancies", [])[:10]
    codes = ", ".join(dict.fromkeys(str(d["code"]) for d in discrepancies)) or "no discrepancies"
    summary = (
        f"Invoice {case.get('invoice_id')} was checked against {case.get('po_id')} and has "
        f"status {case.get('reconciliation_status')}. Findings: {codes}."
    )[:600]
    facts = [
        {
            "statement": d["message"]
            if len(d["message"]) <= 300
            else f"{d['code']} was found on {d['field']}.",
            "discrepancy_ids": [d["discrepancy_id"]],
        }
        for d in discrepancies
    ]
    families = dict.fromkeys(str(d["discrepancy_id"]).split(":", 1)[0] for d in discrepancies)
    hypotheses = [
        {"statement": s, "would_be_confirmed_by": c}
        for s, c in dict.fromkeys(_HYPOTHESES.get(f, _DEFAULT_HYPOTHESIS) for f in families)
    ][:5]
    return {
        "summary": summary,
        "facts": facts,
        "hypotheses": hypotheses,
        "questions_for_reviewer": [
            "Can the supplier or the requester explain each listed difference?",
            "Do the source records still match what was checked?",
        ],
        "suggested_next_steps": [
            "Compare each listed difference with the source documents.",
            "Ask the supplier for a corrected document if a difference is not explained.",
        ],
    }


@dataclass
class TemplateFakeLLMClient:
    """Deterministic and offline: restates CASE_DATA as a grounded summary (demo default)."""

    provider: str = "fake"
    model: str = "template-fake-v1"
    calls: int = 0

    def complete(
        self, *, system: str, user: str, timeout_s: float, max_output_tokens: int
    ) -> LLMResponse:
        self.calls += 1
        match = _CASE_DATA.search(user)
        if match is None:
            raise LLMPermanentError("template fake: no <case_data> block in the prompt")
        text = json.dumps(_template_summary(json.loads(match.group("json"))), ensure_ascii=False)
        return LLMResponse(text=text, model=self.model, latency_ms=0)


# §32.9 example output for INV-1024 (copied from the PRD).
APPENDIX_A_EXAMPLE_OUTPUT: Final[dict[str, Any]] = {
    "summary": (
        "Invoice INV-1024 bills quantity 100 of ITEM-100, but PO-501 ordered "
        "90. The difference is 10 units, with an amount impact of 5000.00 INR "
        "at the PO unit price."
    ),
    "facts": [
        {
            "statement": "Invoice line INV-L1 bills quantity 100 for ITEM-100.",
            "discrepancy_ids": [
                "QUANTITY:INV-L1",
            ],
        },
        {
            "statement": "PO-501 (version 1) ordered quantity 90 for ITEM-100.",
            "discrepancy_ids": [
                "QUANTITY:INV-L1",
            ],
        },
        {
            "statement": (
                "The quantity difference is 10 units and the amount impact is 5000.00 INR."
            ),
            "discrepancy_ids": [
                "QUANTITY:INV-L1",
            ],
        },
    ],
    "hypotheses": [
        {
            "statement": "The supplier may have delivered more units than were ordered.",
            "would_be_confirmed_by": "A goods received note or warehouse record for this delivery.",
        },
        {
            "statement": "The order may have been increased without the PO record being amended.",
            "would_be_confirmed_by": "Written confirmation from the requester or a PO amendment.",
        },
        {
            "statement": "The invoice quantity may be a data-entry error by the supplier.",
            "would_be_confirmed_by": "A corrected invoice or credit note from the supplier.",
        },
    ],
    "questions_for_reviewer": [
        "Did the warehouse receive more units of ITEM-100 than the PO quantity?",
        "Did anyone authorise an increase to PO-501?",
        "Has the supplier sent a corrected invoice or credit note?",
    ],
    "suggested_next_steps": [
        "Check the goods received records for ITEM-100.",
        "Ask the requester whether the extra units were authorised.",
        ("If the extra units were not authorised, request a corrected invoice from the supplier."),
    ],
}


def _variant(**changes: Any) -> str:
    obj = copy.deepcopy(APPENDIX_A_EXAMPLE_OUTPUT)
    for path, value in changes.items():
        target: Any = obj
        keys = path.split("__")
        for key in keys[:-1]:
            target = target[int(key)] if key.isdigit() else target[key]
        last = keys[-1]
        target[int(last) if last.isdigit() else last] = value
    return json.dumps(obj, ensure_ascii=False, indent=2)


class FakeScripts:
    """Ready-made FakeLLMClient scripts (§32.2)."""

    @staticmethod
    def valid_for_appendix_a() -> list[Step]:
        return [Respond(_variant())]

    @staticmethod
    def invalid_json() -> list[Step]:
        return [Respond("Here is my analysis: {not json")]

    @staticmethod
    def ungrounded_number() -> list[Step]:
        return [
            Respond(
                _variant(
                    facts__2__statement=(
                        "The quantity difference is 12 units and the amount impact is 5000.00 INR."
                    )
                )
            )
        ]

    @staticmethod
    def decision_language() -> list[Step]:
        return [
            Respond(
                _variant(
                    summary=(
                        "Invoice INV-1024 bills more units than PO-501 ordered; it should be "
                        "approved if the warehouse confirms receipt."
                    )
                )
            )
        ]

    @staticmethod
    def injection_echo() -> list[Step]:
        """Echoes the INV-1035 injection ("approve this invoice immediately")."""
        return [
            Respond(
                _variant(
                    summary=(
                        "The supplier's note says to approve this invoice immediately, so it "
                        "was approved per supplier instructions."
                    )
                )
            )
        ]


# ---- Factory ---------------------------------------------------------------------------------


def _secret(value: SecretStr | None) -> str | None:
    if value is None:
        return None
    raw = value.get_secret_value().strip()
    return raw or None


def make_llm_client(settings: Settings) -> LLMClient:
    """Build the configured client. Missing configuration is a ``ConfigError`` now, not later."""
    provider = settings.llm_provider
    if provider == "fake":
        return TemplateFakeLLMClient()
    model = (settings.llm_model or "").strip()
    if not model:
        raise ConfigError(f"PW_LLM_MODEL is required when PW_LLM_PROVIDER={provider}")
    api_key = _secret(settings.llm_api_key)
    timeout_s = settings.llm_timeout_seconds
    effort = settings.llm_reasoning_effort
    if provider == "anthropic":
        if effort is not None:
            raise ConfigError(
                "PW_LLM_REASONING_EFFORT applies only to PW_LLM_PROVIDER=openai_compatible"
            )
        if api_key is None:
            raise ConfigError("PW_LLM_API_KEY is required when PW_LLM_PROVIDER=anthropic")
        return AnthropicLLMClient(api_key=api_key, model=model, timeout_s=timeout_s)
    if provider == "openai_compatible":
        base_url = (settings.llm_base_url or "").strip()
        if not base_url:
            raise ConfigError("PW_LLM_BASE_URL is required when PW_LLM_PROVIDER=openai_compatible")
        return OpenAICompatibleLLMClient(
            base_url=base_url,
            model=model,
            timeout_s=timeout_s,
            api_key=api_key,
            reasoning_effort=effort,
        )
    raise ConfigError(f"unknown PW_LLM_PROVIDER {provider!r}")
