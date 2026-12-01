"""Money: the most important value object in an AP system.

Financial correctness is non-negotiable here, so money is **never a float**.
It is stored as an integer number of minor units (cents) together with an ISO
4217 currency code. All arithmetic is exact, currency-checked, and uses
banker's rounding only at explicit, documented points (tax, proration).

Two invoices for "$100.00" that disagree by a rounding cent become a payment
discrepancy and a failed three-way match, so the type refuses to silently mix
currencies or lose precision.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

from ledgermind.core.errors import ValidationError

# Minor-unit exponent per currency (most are 2; JPY/KRW are 0; some are 3).
_MINOR_UNITS: dict[str, int] = {
    "USD": 2, "EUR": 2, "GBP": 2, "INR": 2, "CAD": 2, "AUD": 2, "CHF": 2,
    "JPY": 0, "KRW": 0, "BHD": 3, "KWD": 3, "OMR": 3,
}
DEFAULT_CURRENCY = "USD"


class CurrencyMismatchError(ValidationError, ValueError):
    """Raised when two Money values of different currencies are combined.

    Part of the error taxonomy (-> HTTP 422, code ``validation_error``) rather
    than a bare ``ValueError``: a vendor billing in EUR against a USD purchase
    order is bad *input*, which the caller can see and fix, not an internal
    fault that should surface as a 500. ``ValueError`` stays in the bases so
    existing ``except ValueError`` handlers keep working.
    """


def minor_units(currency: str) -> int:
    return _MINOR_UNITS.get(currency.upper(), 2)


@dataclass(frozen=True, slots=True, order=False)
class Money:
    minor: int  # integer amount in the currency's minor unit (e.g. cents)
    currency: str = DEFAULT_CURRENCY

    def __post_init__(self) -> None:
        object.__setattr__(self, "currency", self.currency.upper())
        if len(self.currency) != 3 or not self.currency.isalpha():
            raise ValidationError(f"invalid currency code {self.currency!r}",
                                  details={"currency": self.currency})
        if not isinstance(self.minor, int):
            raise TypeError("Money.minor must be an int (minor units)")

    # -- constructors ---------------------------------------------------- #
    @classmethod
    def zero(cls, currency: str = DEFAULT_CURRENCY) -> Money:
        return cls(0, currency)

    @classmethod
    def from_major(cls, amount: str | int | float | Decimal, currency: str = DEFAULT_CURRENCY) -> Money:
        """Build from a human amount ("1234.56"). Strings are preferred to avoid
        float imprecision; floats are accepted but rounded through Decimal."""
        exp = minor_units(currency)
        quant = Decimal(1).scaleb(-exp)
        value = Decimal(str(amount)) if isinstance(amount, float) else Decimal(amount)
        minor = int((value / quant).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
        return cls(minor, currency)

    # -- views ----------------------------------------------------------- #
    @property
    def major(self) -> Decimal:
        exp = minor_units(self.currency)
        return (Decimal(self.minor) * Decimal(1).scaleb(-exp)).quantize(Decimal(1).scaleb(-exp))

    def _assert_same(self, other: Money) -> None:
        if self.currency != other.currency:
            raise CurrencyMismatchError(f"{self.currency} vs {other.currency}")

    # -- arithmetic ------------------------------------------------------ #
    def __add__(self, other: Money) -> Money:
        self._assert_same(other)
        return Money(self.minor + other.minor, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._assert_same(other)
        return Money(self.minor - other.minor, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.minor, self.currency)

    def __mul__(self, factor: int | Decimal | str) -> Money:
        """Multiply by a scalar (e.g. quantity). Rounds half-even to minor units."""
        value = (Decimal(self.minor) * Decimal(str(factor) if isinstance(factor, float) else factor))
        return Money(int(value.quantize(Decimal(1), rounding=ROUND_HALF_EVEN)), self.currency)

    def percent(self, pct: Decimal | str | float) -> Money:
        """A percentage of this amount (e.g. tax, early-pay discount)."""
        rate = Decimal(str(pct)) / Decimal(100)
        value = Decimal(self.minor) * rate
        return Money(int(value.quantize(Decimal(1), rounding=ROUND_HALF_EVEN)), self.currency)

    def abs(self) -> Money:
        return Money(abs(self.minor), self.currency)

    # -- comparison ------------------------------------------------------ #
    def __lt__(self, other: Money) -> bool:
        self._assert_same(other)
        return self.minor < other.minor

    def __le__(self, other: Money) -> bool:
        self._assert_same(other)
        return self.minor <= other.minor

    def __gt__(self, other: Money) -> bool:
        self._assert_same(other)
        return self.minor > other.minor

    def __ge__(self, other: Money) -> bool:
        self._assert_same(other)
        return self.minor >= other.minor

    @property
    def is_zero(self) -> bool:
        return self.minor == 0

    @property
    def is_positive(self) -> bool:
        return self.minor > 0

    @property
    def is_negative(self) -> bool:
        return self.minor < 0

    def within(self, other: Money, *, abs_tol: Money | None = None, pct_tol: Decimal | str | None = None) -> bool:
        """True if ``self`` is within an absolute and/or percentage tolerance of
        ``other`` -- the core primitive behind three-way-match tolerance checks."""
        self._assert_same(other)
        diff = abs(self.minor - other.minor)
        if abs_tol is not None:
            self._assert_same(abs_tol)
            if diff <= abs_tol.minor:
                return True
        if pct_tol is not None and other.minor != 0:
            allowed = abs(Decimal(other.minor) * Decimal(str(pct_tol)) / Decimal(100))
            if Decimal(diff) <= allowed:
                return True
        return abs_tol is None and pct_tol is None and diff == 0

    def __str__(self) -> str:
        return f"{self.major} {self.currency}"

    def __repr__(self) -> str:
        return f"Money({self.minor}, {self.currency!r})"


def money_sum(items: Iterable[Money], currency: str = DEFAULT_CURRENCY) -> Money:
    total = Money.zero(currency)
    for item in items:
        total = total + item
    return total
