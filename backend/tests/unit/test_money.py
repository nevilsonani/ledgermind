"""Money is the foundation. If it is wrong, nothing above it can be right."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from decimal import Decimal

import pytest

from ledgermind.core.errors import ValidationError
from ledgermind.core.money import (
    DEFAULT_CURRENCY,
    CurrencyMismatchError,
    Money,
    minor_units,
    money_sum,
)


class TestConstruction:
    def test_from_major_decimal_string_is_exact(self):
        assert Money.from_major("1234.56").minor == 123_456

    def test_excess_precision_rounds_half_even_not_half_up(self):
        # Sub-cent input is quantised once, at construction, with banker's
        # rounding -- so repeated .005 values do not all drift the same way
        # and bias a large batch of invoices upward.
        assert Money.from_major("10.005").minor == 1000   # ties to even
        assert Money.from_major("10.015").minor == 1002
        assert Money.from_major("10.006").minor == 1001

    def test_float_input_does_not_corrupt_the_value(self):
        # 0.1 + 0.2 is the canonical float trap; Money must not inherit it.
        assert (Money.from_major(0.1) + Money.from_major(0.2)).minor == 30

    def test_zero_decimal_currency(self):
        # JPY has no minor unit: 500 yen is 500 minor units, not 50000.
        assert minor_units("JPY") == 0
        assert Money.from_major("500", "JPY").minor == 500
        assert str(Money(500, "JPY")) == "500 JPY"

    def test_three_decimal_currency(self):
        # Bahraini dinar has three. Hardcoding 100 anywhere breaks this.
        assert minor_units("BHD") == 3
        assert Money.from_major("1.234", "BHD").minor == 1234

    def test_unknown_currency_assumes_two_decimals(self):
        assert minor_units("ZZZ") == 2

    def test_currency_is_normalised(self):
        assert Money.from_major("1", "usd").currency == "USD"

    def test_invalid_currency_rejected(self):
        with pytest.raises(ValidationError):
            Money(100, "DOLLARS")

    def test_default_currency(self):
        assert Money(1).currency == DEFAULT_CURRENCY


class TestArithmetic:
    def test_accumulation_is_exact_over_many_additions(self):
        # The float equivalent (0.01 added 10,000 times) lands on
        # 100.00000000000144, which would mis-reconcile a payment run.
        total = money_sum([Money.from_major("0.01")] * 10_000)
        assert total.minor == 10_000
        assert total.major == Decimal("100.00")

    def test_mixing_currencies_raises_rather_than_coercing(self):
        # Surfaces as a 422 with a stable code, not an internal error:
        # cross-currency billing is a data problem the caller can fix.
        with pytest.raises(CurrencyMismatchError) as caught:
            Money(100, "USD") + Money(100, "EUR")
        assert isinstance(caught.value, ValidationError)
        assert caught.value.status_code == 422

    def test_subtraction_can_go_negative(self):
        # Credit notes and overpayments are real; clamping at zero would hide them.
        result = Money.from_major("10.00") - Money.from_major("25.00")
        assert result.minor == -1500
        assert result.is_negative

    def test_percent_rounds_half_up_at_the_minor_unit(self):
        # A 2% early-pay discount on 1000.01 is 20.0002 -> 20.00.
        assert Money.from_major("1000.01").percent("2").minor == 2000

    def test_multiplication_by_quantity(self):
        assert (Money.from_major("12.50") * 3).minor == 3750

    def test_abs_and_neg(self):
        assert (-Money.from_major("5.00")).minor == -500
        assert Money.from_major("-5.00").abs().minor == 500


class TestComparison:
    def test_ordering(self):
        assert Money.from_major("1.00") < Money.from_major("2.00")
        assert Money.from_major("2.00") >= Money.from_major("2.00")

    def test_comparing_across_currencies_raises(self):
        with pytest.raises(CurrencyMismatchError):
            _ = Money(1, "USD") < Money(1, "GBP")


class TestTolerance:
    """``within`` drives the 3-way match, so its edges matter."""

    def test_absolute_tolerance_inclusive_at_the_boundary(self):
        a, b = Money.from_major("100.00"), Money.from_major("101.00")
        assert a.within(b, abs_tol=Money.from_major("1.00"))
        assert not a.within(b, abs_tol=Money.from_major("0.99"))

    def test_percentage_tolerance(self):
        invoice, po = Money.from_major("102.00"), Money.from_major("100.00")
        assert invoice.within(po, pct_tol="2")
        assert not invoice.within(po, pct_tol="1.9")

    def test_percentage_is_measured_against_the_reference(self):
        # 2% of the PO (100) is 2.00, not 2% of the invoice.
        assert Money.from_major("98.00").within(Money.from_major("100.00"), pct_tol="2")

    def test_either_tolerance_passing_is_enough(self):
        # A small absolute difference on a tiny amount can blow the percentage
        # while still being immaterial in cash terms.
        assert Money.from_major("1.50").within(
            Money.from_major("1.00"), abs_tol=Money.from_major("1.00"), pct_tol="1")

    def test_no_tolerance_means_exact(self):
        assert Money.from_major("5.00").within(Money.from_major("5.00"))
        assert not Money.from_major("5.00").within(Money.from_major("5.01"))


class TestRepresentation:
    def test_str_is_human_readable(self):
        assert str(Money.from_major("1234.56")) == "1234.56 USD"

    def test_is_hashable_and_value_equal(self):
        # Money is used as a dict key in reconciliation reports.
        assert len({Money(100, "USD"), Money(100, "USD"), Money(100, "EUR")}) == 2

    def test_is_immutable(self):
        # Frozen and slotted: an amount cannot be mutated in place, so a Money
        # passed into a function cannot come back changed.
        with pytest.raises(FrozenInstanceError):
            Money(100).minor = 5  # type: ignore[misc]


class TestMoneySum:
    def test_empty_sum_needs_an_explicit_currency(self):
        assert money_sum([], "EUR") == Money(0, "EUR")

    def test_sum_rejects_mixed_currencies(self):
        with pytest.raises(CurrencyMismatchError):
            money_sum([Money(1, "USD"), Money(1, "EUR")])
