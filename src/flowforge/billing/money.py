"""Exact decimal money, currency registry, rounding, and formatting."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import InitVar, dataclass, field
from decimal import (
    ROUND_05UP,
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    ROUND_UP,
    Decimal,
    InvalidOperation,
    localcontext,
)
from types import MappingProxyType
from typing import Any

from .errors import (
    BillingValidationError,
    CurrencyMismatchError,
    InvalidRoundingModeError,
    UnsupportedCurrencyError,
)

DEFAULT_ROUNDING = ROUND_HALF_EVEN
ROUNDING_MODES: frozenset[str] = frozenset(
    {
        ROUND_05UP,
        ROUND_CEILING,
        ROUND_DOWN,
        ROUND_FLOOR,
        ROUND_HALF_DOWN,
        ROUND_HALF_EVEN,
        ROUND_HALF_UP,
        ROUND_UP,
    }
)
_CURRENCY_CODE_PATTERN = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True, slots=True)
class Currency:
    """An ISO 4217 currency with its minor-unit precision and symbol."""

    code: str
    minor_units: int = 2
    symbol: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.code, str):
            raise UnsupportedCurrencyError(self.code)
        normalized = self.code.strip().upper()
        if _CURRENCY_CODE_PATTERN.fullmatch(normalized) is None:
            raise UnsupportedCurrencyError(self.code)
        object.__setattr__(self, "code", normalized)
        if (
            isinstance(self.minor_units, bool)
            or not isinstance(self.minor_units, int)
            or not 0 <= self.minor_units <= 4
        ):
            raise BillingValidationError(
                "Currency minor_units must be an integer between 0 and 4",
                details={"field": "minor_units", "value": self.minor_units},
            )
        if not isinstance(self.symbol, str):
            raise BillingValidationError(
                "Currency symbol must be a string",
                details={"field": "symbol", "value_type": type(self.symbol).__name__},
            )
        if not self.symbol:
            object.__setattr__(self, "symbol", normalized)

    @property
    def quantum(self) -> Decimal:
        """Return the smallest representable unit for this currency."""

        return Decimal(1).scaleb(-self.minor_units)

    @classmethod
    def from_code(cls, code: str) -> Currency:
        """Return a registered currency by its three-letter code."""

        return resolve_currency(code)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the currency."""

        return {
            "code": self.code,
            "minor_units": self.minor_units,
            "symbol": self.symbol,
        }


def _cur(code: str, minor_units: int, symbol: str) -> Currency:
    return Currency(code=code, minor_units=minor_units, symbol=symbol)


SUPPORTED_CURRENCIES: Mapping[str, Currency] = MappingProxyType(
    {
        currency.code: currency
        for currency in (
            _cur("USD", 2, "$"),
            _cur("EUR", 2, "€"),
            _cur("GBP", 2, "£"),
            _cur("JPY", 0, "¥"),
            _cur("CNY", 2, "¥"),
            _cur("KRW", 0, "₩"),
            _cur("CAD", 2, "C$"),
            _cur("AUD", 2, "A$"),
            _cur("NZD", 2, "NZ$"),
            _cur("CHF", 2, "CHF"),
            _cur("INR", 2, "₹"),
            _cur("BRL", 2, "R$"),
            _cur("MXN", 2, "MX$"),
            _cur("SGD", 2, "S$"),
            _cur("HKD", 2, "HK$"),
            _cur("SEK", 2, "kr"),
            _cur("NOK", 2, "kr"),
            _cur("DKK", 2, "kr"),
            _cur("PLN", 2, "zł"),
            _cur("ZAR", 2, "R"),
            _cur("AED", 2, "AED"),
            _cur("SAR", 2, "SAR"),
            _cur("TRY", 2, "₺"),
            _cur("TWD", 2, "NT$"),
            _cur("THB", 2, "฿"),
            _cur("MYR", 2, "RM"),
            _cur("PHP", 2, "₱"),
            _cur("IDR", 2, "Rp"),
            _cur("VND", 0, "₫"),
            _cur("CLP", 0, "CLP"),
            _cur("KWD", 3, "KD"),
            _cur("BHD", 3, "BD"),
            _cur("OMR", 3, "OMR"),
        )
    }
)


def resolve_currency(value: Currency | str) -> Currency:
    """Resolve a :class:`Currency` or registered ISO code."""

    if isinstance(value, Currency):
        return value
    if not isinstance(value, str):
        raise UnsupportedCurrencyError(value)
    code = value.strip().upper()
    currency = SUPPORTED_CURRENCIES.get(code)
    if currency is None:
        raise UnsupportedCurrencyError(value, supported=tuple(sorted(SUPPORTED_CURRENCIES)))
    return currency


def ensure_decimal(value: Decimal | int | str, *, field_name: str = "amount") -> Decimal:
    """Convert an exact numeric input to a finite Decimal, rejecting floats."""

    if isinstance(value, bool):
        raise BillingValidationError(
            f"{field_name} must be a Decimal, int, or numeric string",
            details={"field": field_name, "value_type": "bool"},
        )
    if isinstance(value, float):
        raise BillingValidationError(
            f"{field_name} must not be a float; use Decimal for exact money math",
            details={"field": field_name, "value_type": "float"},
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise BillingValidationError(
                f"{field_name} must be a non-empty numeric string",
                details={"field": field_name},
            )
        try:
            result = Decimal(text)
        except InvalidOperation:
            raise BillingValidationError(
                f"{field_name} is not a valid decimal number",
                details={"field": field_name},
            ) from None
    else:
        raise BillingValidationError(
            f"{field_name} must be a Decimal, int, or numeric string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if not result.is_finite():
        raise BillingValidationError(
            f"{field_name} must be finite",
            details={"field": field_name},
        )
    return result


def validate_rounding(rounding: str) -> str:
    """Validate a decimal rounding-mode constant."""

    if not isinstance(rounding, str) or rounding not in ROUNDING_MODES:
        raise InvalidRoundingModeError(rounding)
    return rounding


def quantize_decimal(value: Decimal, minor_units: int, rounding: str = DEFAULT_ROUNDING) -> Decimal:
    """Quantize *value* to a currency precision using *rounding*."""

    mode = validate_rounding(rounding)
    quantum = Decimal(1).scaleb(-minor_units)
    digits = len(value.as_tuple().digits)
    with localcontext() as context:
        context.prec = max(50, digits + minor_units + 10)
        return value.quantize(quantum, rounding=mode)


@dataclass(frozen=True, slots=True)
class Money:
    """An immutable monetary amount rounded to its currency's minor units."""

    amount: Decimal
    currency: Currency = field(default_factory=lambda: SUPPORTED_CURRENCIES["USD"])
    rounding: InitVar[str] = DEFAULT_ROUNDING

    def __post_init__(self, rounding: str) -> None:
        mode = validate_rounding(rounding)
        currency = resolve_currency(self.currency)
        amount = ensure_decimal(self.amount, field_name="amount")
        object.__setattr__(self, "currency", currency)
        object.__setattr__(self, "amount", quantize_decimal(amount, currency.minor_units, mode))

    @property
    def minor_units(self) -> int:
        """Return the minor-unit precision of the amount's currency."""

        return self.currency.minor_units

    @property
    def is_zero(self) -> bool:
        return self.amount == 0

    @property
    def is_negative(self) -> bool:
        return self.amount < 0

    @property
    def is_positive(self) -> bool:
        return self.amount > 0

    @classmethod
    def zero(cls, currency: Currency | str = "USD") -> Money:
        """Return a zero amount in *currency*."""

        return cls(Decimal("0"), currency)

    @classmethod
    def total(cls, items: Iterable[Money], *, currency: Currency | str | None = None) -> Money:
        """Sum *items*, enforcing a single currency."""

        materialized = tuple(items)
        if not materialized:
            return cls.zero(currency if currency is not None else "USD")
        result = materialized[0]
        for item in materialized[1:]:
            result = result.add(item)
        if currency is not None and resolve_currency(currency) != result.currency:
            raise CurrencyMismatchError(
                expected=resolve_currency(currency).code,
                actual=result.currency.code,
                operation="total",
            )
        return result

    def _require_money(self, other: object, *, operation: str) -> Money:
        if not isinstance(other, Money):
            raise BillingValidationError(
                f"{operation} requires a Money operand",
                details={"operation": operation, "value_type": type(other).__name__},
            )
        if other.currency != self.currency:
            raise CurrencyMismatchError(
                expected=self.currency.code,
                actual=other.currency.code,
                operation=operation,
            )
        return other

    def add(self, other: Money, *, rounding: str = DEFAULT_ROUNDING) -> Money:
        """Add another amount in the same currency."""

        validate_rounding(rounding)
        operand = self._require_money(other, operation="add")
        return Money(self.amount + operand.amount, self.currency, rounding=rounding)

    def subtract(self, other: Money, *, rounding: str = DEFAULT_ROUNDING) -> Money:
        """Subtract another amount in the same currency."""

        validate_rounding(rounding)
        operand = self._require_money(other, operation="subtract")
        return Money(self.amount - operand.amount, self.currency, rounding=rounding)

    def multiply(self, factor: Decimal | int | str, *, rounding: str = DEFAULT_ROUNDING) -> Money:
        """Multiply by an exact scalar and round to the currency precision."""

        validate_rounding(rounding)
        scalar = ensure_decimal(factor, field_name="factor")
        return Money(self.amount * scalar, self.currency, rounding=rounding)

    def divide(self, divisor: Decimal | int | str, *, rounding: str = DEFAULT_ROUNDING) -> Money:
        """Divide by a non-zero exact scalar and round to currency precision."""

        mode = validate_rounding(rounding)
        scalar = ensure_decimal(divisor, field_name="divisor")
        if scalar == 0:
            raise BillingValidationError("divisor must not be zero", details={"field": "divisor"})
        with localcontext() as context:
            context.prec = 50
            quotient = self.amount / scalar
        return Money(quotient, self.currency, rounding=mode)

    def ratio(self, other: Money) -> Decimal:
        """Return the exact decimal ratio ``self / other`` for the same currency."""

        operand = self._require_money(other, operation="ratio")
        if operand.amount == 0:
            raise BillingValidationError("divisor amount must not be zero", details={"field": "other"})
        with localcontext() as context:
            context.prec = 50
            return self.amount / operand.amount

    def __add__(self, other: object) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        return self.add(other)

    def __radd__(self, other: object) -> Money:
        if isinstance(other, int) and not isinstance(other, bool) and other == 0:
            return self
        if isinstance(other, Decimal) and other == 0:
            return self
        return NotImplemented

    def __sub__(self, other: object) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        return self.subtract(other)

    def __mul__(self, factor: Decimal | int | str) -> Money:
        return self.multiply(factor)

    def __rmul__(self, factor: Decimal | int | str) -> Money:
        return self.multiply(factor)

    def __truediv__(self, divisor: Decimal | int | str) -> Money:
        return self.divide(divisor)

    def __neg__(self) -> Money:
        return Money(-self.amount, self.currency)

    def __pos__(self) -> Money:
        return self

    def __abs__(self) -> Money:
        return Money(abs(self.amount), self.currency)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        operand = self._require_money(other, operation="compare")
        return self.amount < operand.amount

    def __le__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        operand = self._require_money(other, operation="compare")
        return self.amount <= operand.amount

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        operand = self._require_money(other, operation="compare")
        return self.amount > operand.amount

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        operand = self._require_money(other, operation="compare")
        return self.amount >= operand.amount

    def format(
        self,
        *,
        symbol: bool = True,
        include_code: bool = False,
        grouping: bool = True,
        decimal_places: int | None = None,
    ) -> str:
        """Format the amount for display without locale side effects."""

        if decimal_places is not None:
            if isinstance(decimal_places, bool) or not isinstance(decimal_places, int):
                raise BillingValidationError(
                    "decimal_places must be an integer",
                    details={"field": "decimal_places", "value_type": type(decimal_places).__name__},
                )
            if decimal_places < 0 or decimal_places > 4:
                raise BillingValidationError(
                    "decimal_places must be between 0 and 4",
                    details={"field": "decimal_places", "value": decimal_places},
                )
            places = decimal_places
            shown = quantize_decimal(abs(self.amount), places, ROUND_HALF_EVEN)
        else:
            places = self.currency.minor_units
            shown = abs(self.amount)
        number = format(shown, f",.{places}f" if grouping else f".{places}f")
        sign = "-" if self.amount < 0 and shown != 0 else ""
        if symbol:
            body = f"{self.currency.symbol}{number}"
            if include_code:
                return f"{sign}{body} {self.currency.code}"
            return f"{sign}{body}"
        if include_code:
            return f"{sign}{self.currency.code} {number}"
        return f"{sign}{number}"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible dictionary with an exact decimal string."""

        return {
            "amount": format(self.amount, "f"),
            "currency": self.currency.code,
            "minor_units": self.currency.minor_units,
        }

    def to_json(self) -> str:
        """Serialize the amount to deterministic JSON."""

        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Money:
        """Reconstruct a :class:`Money` from :meth:`to_dict` output."""

        if not isinstance(data, Mapping):
            raise BillingValidationError(
                "Money payload must be a mapping",
                details={"value_type": type(data).__name__},
            )
        if "amount" not in data or "currency" not in data:
            raise BillingValidationError(
                "Money payload requires amount and currency",
                details={"keys": sorted(str(key) for key in data)},
            )
        amount = data["amount"]
        currency = data["currency"]
        if isinstance(amount, float) or isinstance(currency, float):
            raise BillingValidationError("Money payload must not contain floats")
        if not isinstance(amount, (Decimal, int, str)) or not isinstance(currency, str):
            raise BillingValidationError(
                "Money payload has invalid field types",
                details={"amount_type": type(amount).__name__, "currency_type": type(currency).__name__},
            )
        return cls(amount, currency)

    @classmethod
    def from_json(cls, payload: str) -> Money:
        """Deserialize a :class:`Money` from JSON produced by :meth:`to_json`."""

        if not isinstance(payload, str):
            raise BillingValidationError("Money JSON payload must be a string")
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            raise BillingValidationError("Money JSON payload is invalid") from None
        if not isinstance(data, Mapping):
            raise BillingValidationError("Money JSON payload must be an object")
        return cls.from_dict(data)

    def __str__(self) -> str:
        return self.format()


__all__ = [
    "DEFAULT_ROUNDING",
    "ROUNDING_MODES",
    "SUPPORTED_CURRENCIES",
    "Currency",
    "Money",
    "ensure_decimal",
    "quantize_decimal",
    "resolve_currency",
    "validate_rounding",
]
