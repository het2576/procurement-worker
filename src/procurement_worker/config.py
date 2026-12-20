"""Settings (.env) + RulesConfig + ReviewerRegistry (TOML).

Only ``Settings`` reads environment variables. There are no global singletons: callers
receive configuration objects explicitly. Every load error is a ``ConfigError`` whose
message names the file and the key.
"""

from __future__ import annotations

import decimal
import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from procurement_worker.errors import ConfigError
from procurement_worker.models import (
    ApprovalChoice,
    DiscrepancyCode,
    ReconciliationStatus,
    Severity,
)

# ---------------------------------------------------------------------------------
# Runtime settings (.env, PW_*)
# ---------------------------------------------------------------------------------


class Settings(BaseSettings):
    """Runtime settings from environment variables prefixed ``PW_`` (PRD §29.3)."""

    model_config = SettingsConfigDict(
        env_prefix="PW_",
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
        frozen=True,
    )

    env: Literal["development", "production"] = "development"
    worker_db_path: Path = Path("var/worker.sqlite3")
    checkpoint_db_path: Path = Path("var/checkpoints.sqlite3")
    po_directory: Path = Path("data/purchase_orders")
    rules_path: Path = Path("config/rules.toml")
    reviewers_path: Path = Path("config/reviewers.dev.toml")
    # Web dashboard (static files, served by `serve` when the folder exists) and the synthetic
    # invoices it offers as samples. Both are development conveniences.
    frontend_dir: Path = Path("frontend")
    sample_invoices_dir: Path = Path("data/invoices")

    investigation_enabled: bool = True
    llm_provider: Literal["fake", "anthropic", "openai_compatible"] = "fake"
    llm_model: str | None = None
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_timeout_seconds: float = Field(default=20.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    llm_max_output_tokens: int = Field(default=1024, gt=0)
    # openai_compatible only; unset sends nothing and keeps the provider's default thinking level.
    llm_reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = None

    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"
    run_live_tests: bool = False


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    """Load ``Settings``; ``env_file=None`` reads only the process environment."""
    try:
        return Settings(_env_file=env_file)  # type: ignore[call-arg]
    except ValidationError as exc:
        raise ConfigError(_format_validation_error("environment (PW_*)", exc)) from None


# ---------------------------------------------------------------------------------
# Business rules (config/rules.toml, PRD §29.1)
# ---------------------------------------------------------------------------------


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MoneyConfig(_Frozen):
    rounding: str
    max_quantity_decimal_places: int = Field(ge=0, le=6)
    max_unit_price_decimal_places: int = Field(ge=0, le=6)

    @field_validator("rounding")
    @classmethod
    def _known_rounding(cls, v: str) -> str:
        if not v.startswith("ROUND_") or not isinstance(getattr(decimal, v, None), str):
            raise ValueError(f"{v!r} is not a decimal rounding constant (e.g. 'ROUND_HALF_UP')")
        return v

    @property
    def rounding_mode(self) -> str:
        """The ``decimal`` module constant (e.g. ``decimal.ROUND_HALF_UP``)."""
        mode: str = getattr(decimal, self.rounding)
        return mode


def _decimal_from_string(v: Any) -> Any:
    if isinstance(v, float):
        raise ValueError(
            f'must be a string such as "0.00", not a TOML float ({v!r}); floats are not '
            "allowed for money"
        )
    if isinstance(v, bool):
        raise ValueError('must be a string such as "0.00", not a boolean')
    if isinstance(v, int | str):
        try:
            return Decimal(str(v).strip())
        except decimal.InvalidOperation:
            raise ValueError(f"{v!r} is not a decimal number") from None
    return v


class CurrencyConfig(_Frozen):
    precision: int = Field(ge=0, le=4)
    amount_tolerance: Decimal = Field(ge=0)

    _parse_tol = field_validator("amount_tolerance", mode="before")(_decimal_from_string)

    @field_validator("amount_tolerance")
    @classmethod
    def _finite(cls, v: Decimal) -> Decimal:
        if not v.is_finite():
            raise ValueError("must be a finite decimal")
        return v


class MatchingConfig(_Frozen):
    strategy: Literal["item_id"]
    allowed_po_statuses: tuple[str, ...] = Field(min_length=1)
    compare_descriptions: bool = True


class ClassificationConfig(_Frozen):
    blocking_codes: tuple[DiscrepancyCode, ...]
    incomplete_codes: tuple[DiscrepancyCode, ...]

    @model_validator(mode="after")
    def _disjoint(self) -> ClassificationConfig:
        overlap = sorted(set(self.blocking_codes) & set(self.incomplete_codes))
        if overlap:
            raise ValueError(
                "blocking_codes and incomplete_codes must be disjoint; both contain "
                + ", ".join(overlap)
            )
        for name in ("blocking_codes", "incomplete_codes"):
            if DiscrepancyCode.PO_NOT_FOUND in getattr(self, name):
                raise ValueError(f"{name} must not contain PO_NOT_FOUND (set by the workflow)")
        return self


class ReviewConfig(_Frozen):
    approvable_statuses: tuple[ReconciliationStatus, ...]
    max_review_cycles: int = Field(ge=1)
    sla_hours: int = Field(gt=0)
    reason_min_length: int = Field(ge=1)
    correctable_fields: tuple[str, ...]
    permissions: dict[str, tuple[ApprovalChoice, ...]] = Field(min_length=1)


class ExecutionConfig(_Frozen):
    max_action_attempts: int = Field(ge=1)
    ap_call_timeout_seconds: float = Field(gt=0)


class InvestigationConfig(_Frozen):
    statuses: tuple[ReconciliationStatus, ...]
    max_description_chars: int = Field(gt=0)
    prompt_version: str = Field(min_length=1)


class RulesConfig(_Frozen):
    rules_version: str = Field(min_length=1)
    money: MoneyConfig
    currencies: dict[str, CurrencyConfig] = Field(min_length=1)
    matching: MatchingConfig
    classification: ClassificationConfig
    severity: dict[DiscrepancyCode, Severity]
    review: ReviewConfig
    execution: ExecutionConfig
    investigation: InvestigationConfig

    @field_validator("currencies")
    @classmethod
    def _iso_codes(cls, v: dict[str, CurrencyConfig]) -> dict[str, CurrencyConfig]:
        bad = [k for k in v if len(k) != 3 or not k.isalpha() or not k.isupper()]
        if bad:
            raise ValueError(f"currency keys must be ISO-4217 alpha-3 upper-case: {bad}")
        return v

    @model_validator(mode="after")
    def _severity_complete(self) -> RulesConfig:
        missing = [c.value for c in DiscrepancyCode if c not in self.severity]
        if missing:
            raise ValueError("severity: missing entries for " + ", ".join(missing))
        return self

    def currency(self, code: str) -> CurrencyConfig:
        try:
            return self.currencies[code]
        except KeyError:
            raise ValueError(f"currency {code!r} is not configured") from None


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"{path}: file not found") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from None


def _format_validation_error(source: str, exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        key = ".".join(str(p) for p in err["loc"]) or "(root)"
        msg = err["msg"].removeprefix("Value error, ")
        parts.append(f"{key}: {msg}")
    return f"{source}: " + "; ".join(parts)


def load_rules(path: str | Path) -> RulesConfig:
    path = Path(path)
    data = _read_toml(path)
    try:
        return RulesConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(str(path), exc)) from None


# ---------------------------------------------------------------------------------
# Development-only identities (config/reviewers.dev.toml, PRD §29.2, §30.1)
# ---------------------------------------------------------------------------------


class Reviewer(_Frozen):
    id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    role: str = Field(min_length=1)
    active: bool = True


class Operator(_Frozen):
    id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)


class ReviewerRegistry(_Frozen):
    """DEVELOPMENT-ONLY identities. This is NOT authentication (PRD §13)."""

    reviewers: tuple[Reviewer, ...] = ()
    operators: tuple[Operator, ...] = ()

    @model_validator(mode="after")
    def _unique_ids(self) -> ReviewerRegistry:
        seen: set[str] = set()
        for ident in [r.id for r in self.reviewers] + [o.id for o in self.operators]:
            if ident.lower().startswith("system"):
                raise ValueError(f"id {ident!r} must not start with 'system'")
            if ident in seen:
                raise ValueError(f"duplicate id {ident!r}")
            seen.add(ident)
        return self

    def get_reviewer(self, reviewer_id: str) -> Reviewer | None:
        return next((r for r in self.reviewers if r.id == reviewer_id), None)

    def is_operator(self, actor_id: str) -> bool:
        return any(o.id == actor_id for o in self.operators)


def load_reviewers(path: str | Path, rules: RulesConfig) -> ReviewerRegistry:
    path = Path(path)
    data = _read_toml(path)
    try:
        registry = ReviewerRegistry.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(str(path), exc)) from None
    for idx, r in enumerate(registry.reviewers):
        if r.role not in rules.review.permissions:
            raise ConfigError(
                f"{path}: reviewers.{idx}.role: role {r.role!r} of {r.id!r} is not in "
                f"rules review.permissions ({', '.join(sorted(rules.review.permissions))})"
            )
    return registry
