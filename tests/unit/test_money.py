"""T1.1: decimal money helpers."""

from __future__ import annotations

import inspect
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from procurement_worker import money
from procurement_worker.config import CurrencyConfig, RulesConfig, load_rules
from procurement_worker.money import (
    amounts_equal,
    decimal_places,
    expected_tax,
    format_amount,
    format_signed,
    line_amount,
    quantize_amount,
    sum_amounts,
    to_decimal,
)
from tests.conftest import RULES_PATH

_RULES = load_rules(RULES_PATH)  # for Hypothesis tests (function-scoped fixtures don't mix)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("500.00", Decimal("500.00")), (500, Decimal("500")), (" 12.5 ", Decimal("12.5"))],
)
def test_to_decimal_accepts(raw: object, expected: Decimal) -> None:
    result = to_decimal(raw, field="x")
    assert result == expected
    assert str(result) == str(expected)


@pytest.mark.parametrize(
    "raw", [500.0, True, False, "NaN", "Infinity", "-Infinity", "", "  ", "abc"]
)
def test_to_decimal_rejects(raw: object) -> None:
    with pytest.raises(ValueError):
        to_decimal(raw, field="quantity")


def test_float_message_is_actionable() -> None:
    with pytest.raises(ValueError, match="quantity: floats are not allowed"):
        to_decimal(1.5, field="quantity")


def test_decimal_places() -> None:
    assert decimal_places(Decimal("500.00")) == 2
    assert decimal_places(Decimal("5E+3")) == 0
    assert decimal_places(Decimal("0.125")) == 3


def test_round_half_up(rules: RulesConfig) -> None:
    assert quantize_amount(Decimal("0.005"), "INR", rules) == Decimal("0.01")
    # The float trap: round(2.675, 2) == 2.67 in binary floating point.
    assert round(2.675, 2) == 2.67
    assert quantize_amount(Decimal("2.675"), "INR", rules) == Decimal("2.68")


def test_unknown_currency(rules: RulesConfig) -> None:
    with pytest.raises(ValueError, match="XYZ"):
        quantize_amount(Decimal("1"), "XYZ", rules)


def test_line_amount(rules: RulesConfig) -> None:
    assert line_amount(Decimal("100"), Decimal("500.00"), "INR", rules) == Decimal("50000.00")
    assert line_amount(Decimal("90"), Decimal("500.00"), "INR", rules) == Decimal("45000.00")
    assert line_amount(Decimal("3"), Decimal("0.3333"), "INR", rules) == Decimal("1.00")


def _with_tolerance(rules: RulesConfig, tol: str) -> RulesConfig:
    currencies = dict(rules.currencies)
    currencies["INR"] = CurrencyConfig(precision=2, amount_tolerance=Decimal(tol))
    return rules.model_copy(update={"currencies": currencies})


def test_amounts_equal_tolerance(rules: RulesConfig) -> None:
    a, b = Decimal("100.00"), Decimal("100.01")
    assert not amounts_equal(a, b, "INR", rules)
    assert amounts_equal(a, b, "INR", _with_tolerance(rules, "0.01"))
    assert amounts_equal(a, a, "INR", rules)


def test_expected_tax(rules: RulesConfig) -> None:
    assert expected_tax(Decimal("24500.00"), Decimal("0.18"), "INR", rules) == Decimal("4410.00")


def test_format_amount(rules: RulesConfig) -> None:
    assert format_amount(Decimal("5E+3"), "INR", rules) == "5000.00"
    assert format_amount(Decimal("-410"), "INR", rules) == "-410.00"


def test_format_signed() -> None:
    assert format_signed(Decimal("10")) == "+10"
    assert format_signed(Decimal("-410.00")) == "-410.00"


def test_no_float_in_money_source() -> None:
    assert "float(" not in inspect.getsource(money)


quantities = st.decimals(
    min_value=Decimal("0.001"), max_value=Decimal("1000000"), places=3, allow_nan=False
)
prices = st.decimals(
    min_value=Decimal("0"), max_value=Decimal("1000000"), places=4, allow_nan=False
)
amounts = st.decimals(
    min_value=Decimal("0"), max_value=Decimal("1000000000"), places=2, allow_nan=False
)


@given(q=quantities, p=prices)
def test_line_amount_has_currency_precision(q: Decimal, p: Decimal) -> None:
    assert decimal_places(line_amount(q, p, "INR", _RULES)) <= 2


@given(values=st.lists(amounts, max_size=20))
def test_sum_is_order_independent(values: list[Decimal]) -> None:
    assert sum_amounts(values) == sum_amounts(list(reversed(values)))
    assert sum_amounts(values) == sum_amounts(sorted(values))


@given(x=amounts)
def test_amounts_equal_reflexive(x: Decimal) -> None:
    assert amounts_equal(x, x, "INR", _RULES)
