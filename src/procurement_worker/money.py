"""Decimal parsing, quantising, tolerance, formatting.

This module owns every money/quantity arithmetic rule (PRD §8.1, D-03). No other module
rounds ad hoc. Binary floating point is never used: floats are rejected on input.
All arithmetic runs inside ``decimal.localcontext()`` with ``prec=28``; the global
context is never mutated.
"""

from __future__ import annotations

import decimal
from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from procurement_worker.config import RulesConfig

PRECISION = 28


def _ctx() -> decimal.Context:
    ctx = decimal.Context(prec=PRECISION)
    ctx.traps[decimal.InvalidOperation] = True
    return ctx


def to_decimal(value: object, *, field: str) -> Decimal:
    """Parse a money/quantity value. Accepts ``Decimal``, ``int`` (not ``bool``) or ``str``."""
    if isinstance(value, bool):
        raise ValueError(f"{field}: booleans are not numbers")
    if isinstance(value, float):
        raise ValueError(f"{field}: floats are not allowed for money or quantities; send a string")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field}: empty string is not a number")
        try:
            result = Decimal(text)
        except decimal.InvalidOperation:
            raise ValueError(f"{field}: {value[:40]!r} is not a decimal number") from None
    else:
        raise ValueError(f"{field}: expected a decimal string, got {type(value).__name__}")
    if not result.is_finite():
        raise ValueError(f"{field}: NaN and Infinity are not allowed")
    return result


def decimal_places(value: Decimal) -> int:
    """Digits after the decimal point (``Decimal("500.00")`` → 2, ``Decimal("5E+3")`` → 0)."""
    if not value.is_finite():
        raise ValueError("decimal_places requires a finite value")
    exponent = value.as_tuple().exponent
    assert isinstance(exponent, int)
    return max(0, -exponent)


def _precision(currency: str, rules: RulesConfig) -> int:
    return rules.currency(currency).precision


def quantize_amount(value: Decimal, currency: str, rules: RulesConfig) -> Decimal:
    """Round ``value`` to the currency precision with the configured rounding mode."""
    exp = Decimal(1).scaleb(-_precision(currency, rules))
    with decimal.localcontext(_ctx()):
        return value.quantize(exp, rounding=rules.money.rounding_mode)


def amounts_equal(a: Decimal, b: Decimal, currency: str, rules: RulesConfig) -> bool:
    """``|quantize(a) - quantize(b)| <= amount_tolerance`` for the currency."""
    tolerance = rules.currency(currency).amount_tolerance
    with decimal.localcontext(_ctx()):
        diff = abs(quantize_amount(a, currency, rules) - quantize_amount(b, currency, rules))
        return diff <= tolerance


def line_amount(
    quantity: Decimal, unit_price: Decimal, currency: str, rules: RulesConfig
) -> Decimal:
    """``quantize(quantity × unit_price)``."""
    with decimal.localcontext(_ctx()):
        product = quantity * unit_price
    return quantize_amount(product, currency, rules)


def multiply(a: Decimal, b: Decimal) -> Decimal:
    """Exact product under the module's context (no rounding to currency precision)."""
    with decimal.localcontext(_ctx()):
        return a * b


def subtract(a: Decimal, b: Decimal) -> Decimal:
    """``a - b`` under the module's context."""
    with decimal.localcontext(_ctx()):
        return a - b


def add(a: Decimal, b: Decimal) -> Decimal:
    """``a + b`` under the module's context."""
    with decimal.localcontext(_ctx()):
        return a + b


def sum_amounts(values: Iterable[Decimal]) -> Decimal:
    """Sum starting from ``Decimal("0")``."""
    total = Decimal("0")
    with decimal.localcontext(_ctx()):
        for v in values:
            total += v
    return total


def expected_tax(subtotal: Decimal, rate: Decimal, currency: str, rules: RulesConfig) -> Decimal:
    """``quantize(subtotal × rate)``."""
    with decimal.localcontext(_ctx()):
        product = subtotal * rate
    return quantize_amount(product, currency, rules)


def format_amount(value: Decimal, currency: str, rules: RulesConfig) -> str:
    """Fixed-point with the currency precision, never an exponent (``5E+3`` → ``"5000.00"``)."""
    return f"{quantize_amount(value, currency, rules):f}"


def format_decimal(value: Decimal) -> str:
    """Plain rendering of a decimal value for evidence and messages (``str(Decimal)``)."""
    return str(value)


def format_signed(value: Decimal) -> str:
    """Signed rendering (``+10``, ``-410.00``) as used in discrepancy messages."""
    return f"{value:+}"


def ratio(numerator: int, denominator: int, places: int = 4) -> Decimal:
    """``numerator / denominator`` rounded half-up to ``places`` (evaluation metrics, §34.3)."""
    if denominator <= 0:
        raise ValueError("ratio needs a positive denominator")
    with decimal.localcontext(_ctx()):
        exact = Decimal(numerator) / Decimal(denominator)
        return exact.quantize(Decimal(1).scaleb(-places), rounding=decimal.ROUND_HALF_UP)
