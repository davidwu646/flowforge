"""Tax rates, inclusive/exclusive conversion, and regional tax tables."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from .errors import (
    BillingValidationError,
    CurrencyMismatchError,
    InvalidTaxRateError,
    TaxError,
    TaxRegionNotFoundError,
)
from .money import (
    DEFAULT_ROUNDING,
    Currency,
    Money,
    ensure_decimal,
    validate_rounding,
)

_REGION_PATTERN = re.compile(r"^[A-Z0-9]{2,}(?:-[A-Z0-9]{1,})*$")
_HUNDRED = Decimal("100")


def _normalize_region(region: object) -> str:
    if not isinstance(region, str) or not region.strip():
        raise BillingValidationError(
            "region must be a non-empty string",
            details={"field": "region", "value_type": type(region).__name__},
        )
    normalized = region.strip().upper().replace("_", "-")
    if len(normalized) > 32 or _REGION_PATTERN.fullmatch(normalized) is None:
        raise BillingValidationError(
            "region must be an alphanumeric code such as US or US-CA",
            details={"field": "region"},
        )
    return normalized


def _require_money(value: object, *, field_name: str = "amount") -> Money:
    if not isinstance(value, Money):
        raise BillingValidationError(
            f"{field_name} must be a Money instance",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _require_non_negative(amount: Money) -> Money:
    if amount.is_negative:
        raise BillingValidationError(
            "tax calculations require a non-negative amount",
            details={"amount": format(amount.amount, "f"), "currency": amount.currency.code},
        )
    return amount


@dataclass(frozen=True, slots=True)
class TaxBreakdown:
    """A consistent net, tax, and gross decomposition."""

    net: Money
    tax: Money
    gross: Money
    rate: Decimal
    name: str
    inclusive: bool

    def __post_init__(self) -> None:
        for field_name in ("net", "tax", "gross"):
            _require_money(getattr(self, field_name), field_name=field_name)
        if not (self.net.currency == self.tax.currency == self.gross.currency):
            raise CurrencyMismatchError(
                expected=self.net.currency.code,
                actual=self.gross.currency.code,
                operation="tax breakdown",
            )
        if self.net.is_negative or self.tax.is_negative or self.gross.is_negative:
            raise BillingValidationError("tax breakdown amounts must be non-negative")
        if self.net + self.tax != self.gross:
            raise BillingValidationError(
                "tax breakdown net plus tax must equal gross",
                details={
                    "net": format(self.net.amount, "f"),
                    "tax": format(self.tax.amount, "f"),
                    "gross": format(self.gross.amount, "f"),
                },
            )

    @property
    def currency(self) -> Currency:
        return self.net.currency

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "rate": format(self.rate, "f"),
            "inclusive": self.inclusive,
            "net": self.net.to_dict(),
            "tax": self.tax.to_dict(),
            "gross": self.gross.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class Tax:
    """A percentage tax rate with inclusive and exclusive conversions."""

    rate: Decimal
    name: str = "Tax"
    inclusive: bool = False

    def __post_init__(self) -> None:
        normalized = ensure_decimal(self.rate, field_name="rate")
        if normalized < 0 or normalized > _HUNDRED:
            raise InvalidTaxRateError(
                "tax rate must be between 0 and 100 percent",
                details={"field": "rate", "value": str(normalized)},
            )
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 100:
            raise BillingValidationError(
                "tax name must be a non-empty string of at most 100 characters",
                details={"field": "name"},
            )
        if not isinstance(self.inclusive, bool):
            raise BillingValidationError(
                "inclusive must be a boolean",
                details={"field": "inclusive", "value_type": type(self.inclusive).__name__},
            )
        object.__setattr__(self, "rate", normalized)

    @property
    def fraction(self) -> Decimal:
        """Return the rate as a decimal fraction, e.g. 8.25% -> 0.0825."""

        return self.rate / _HUNDRED

    def tax_on(self, net: Money, *, rounding: str = DEFAULT_ROUNDING) -> Money:
        """Return tax due on a tax-exclusive net amount."""

        mode = validate_rounding(rounding)
        amount = _require_non_negative(_require_money(net, field_name="net"))
        with localcontext() as context:
            context.prec = 50
            raw = amount.amount * self.rate / _HUNDRED
        return Money(raw, amount.currency, rounding=mode)

    def gross_from_net(self, net: Money, *, rounding: str = DEFAULT_ROUNDING) -> Money:
        """Convert a tax-exclusive net amount to a tax-inclusive gross amount."""

        amount = _require_non_negative(_require_money(net, field_name="net"))
        return amount + self.tax_on(amount, rounding=rounding)

    def net_from_gross(self, gross: Money, *, rounding: str = DEFAULT_ROUNDING) -> Money:
        """Convert a tax-inclusive gross amount to its net amount."""

        mode = validate_rounding(rounding)
        amount = _require_non_negative(_require_money(gross, field_name="gross"))
        divisor = Decimal("1") + self.fraction
        with localcontext() as context:
            context.prec = 50
            raw = amount.amount / divisor
        return Money(raw, amount.currency, rounding=mode)

    def tax_within(self, gross: Money, *, rounding: str = DEFAULT_ROUNDING) -> Money:
        """Extract the tax contained in a tax-inclusive gross amount."""

        amount = _require_non_negative(_require_money(gross, field_name="gross"))
        net = self.net_from_gross(amount, rounding=rounding)
        return amount - net

    def add(self, net: Money, *, rounding: str = DEFAULT_ROUNDING) -> TaxBreakdown:
        """Add tax to a net amount and return the full breakdown."""

        amount = _require_non_negative(_require_money(net, field_name="net"))
        tax = self.tax_on(amount, rounding=rounding)
        return TaxBreakdown(
            net=amount,
            tax=tax,
            gross=amount + tax,
            rate=self.rate,
            name=self.name,
            inclusive=False,
        )

    def extract(self, gross: Money, *, rounding: str = DEFAULT_ROUNDING) -> TaxBreakdown:
        """Extract tax from a gross amount and return the full breakdown."""

        amount = _require_non_negative(_require_money(gross, field_name="gross"))
        net = self.net_from_gross(amount, rounding=rounding)
        tax = amount - net
        return TaxBreakdown(
            net=net,
            tax=tax,
            gross=amount,
            rate=self.rate,
            name=self.name,
            inclusive=True,
        )

    def apply(
        self,
        amount: Money,
        *,
        inclusive: bool | None = None,
        rounding: str = DEFAULT_ROUNDING,
    ) -> TaxBreakdown:
        """Apply the tax using the explicit or configured inclusivity mode."""

        if inclusive is not None and not isinstance(inclusive, bool):
            raise BillingValidationError(
                "inclusive must be a boolean",
                details={"field": "inclusive", "value_type": type(inclusive).__name__},
            )
        mode = self.inclusive if inclusive is None else inclusive
        return self.extract(amount, rounding=rounding) if mode else self.add(amount, rounding=rounding)

    def convert(
        self,
        amount: Money,
        *,
        from_inclusive: bool,
        to_inclusive: bool,
        rounding: str = DEFAULT_ROUNDING,
    ) -> Money:
        """Convert between inclusive and exclusive representations."""

        if not isinstance(from_inclusive, bool) or not isinstance(to_inclusive, bool):
            raise BillingValidationError("from_inclusive and to_inclusive must be booleans")
        money = _require_non_negative(_require_money(amount))
        if from_inclusive == to_inclusive:
            return Money(money.amount, money.currency)
        if from_inclusive:
            return self.net_from_gross(money, rounding=rounding)
        return self.gross_from_net(money, rounding=rounding)


class TaxTable:
    """Regional lookup table with hierarchical fallback and an optional default."""

    def __init__(
        self,
        rates: Mapping[str, Tax | Decimal | int | str] | None = None,
        *,
        default: Tax | None = None,
    ) -> None:
        if default is not None and not isinstance(default, Tax):
            raise BillingValidationError("default must be a Tax instance")
        self._rates: dict[str, Tax] = {}
        self._default = default
        if rates is not None:
            if not isinstance(rates, Mapping):
                raise BillingValidationError("rates must be a mapping of region to tax")
            for region, value in rates.items():
                self.register(region, value)

    @classmethod
    def from_mapping(
        cls,
        rates: Mapping[str, Tax | Decimal | int | str],
        *,
        default: Tax | None = None,
    ) -> TaxTable:
        """Build a table from a mapping of region codes to rates or Tax objects."""

        return cls(rates, default=default)

    @property
    def default(self) -> Tax | None:
        return self._default

    @property
    def regions(self) -> tuple[str, ...]:
        return tuple(sorted(self._rates))

    def register(
        self,
        region: str,
        tax: Tax | Decimal | int | str,
        *,
        name: str | None = None,
        inclusive: bool = False,
    ) -> Tax:
        """Register or replace the tax for a region."""

        key = _normalize_region(region)
        if isinstance(tax, Tax):
            entry = tax
        else:
            entry = Tax(tax, name=name if name is not None else key, inclusive=inclusive)
        self._rates[key] = entry
        return entry

    def resolve(self, region: str) -> Tax:
        """Resolve a region code, falling back to its parent region or default."""

        key = _normalize_region(region)
        exact = self._rates.get(key)
        if exact is not None:
            return exact
        if "-" in key:
            parent = key.split("-", 1)[0]
            parent_tax = self._rates.get(parent)
            if parent_tax is not None:
                return parent_tax
        if self._default is not None:
            return self._default
        raise TaxRegionNotFoundError(key)

    def tax_for(self, region: str) -> Tax:
        """Alias for :meth:`resolve`."""

        return self.resolve(region)

    def apply(
        self,
        region: str,
        amount: Money,
        *,
        inclusive: bool | None = None,
        rounding: str = DEFAULT_ROUNDING,
    ) -> TaxBreakdown:
        return self.resolve(region).apply(amount, inclusive=inclusive, rounding=rounding)

    def calculate(
        self,
        region: str,
        net: Money,
        *,
        rounding: str = DEFAULT_ROUNDING,
    ) -> TaxBreakdown:
        return self.resolve(region).add(net, rounding=rounding)

    def extract(
        self,
        region: str,
        gross: Money,
        *,
        rounding: str = DEFAULT_ROUNDING,
    ) -> TaxBreakdown:
        return self.resolve(region).extract(gross, rounding=rounding)

    def __contains__(self, region: object) -> bool:
        try:
            self.resolve(region)  # type: ignore[arg-type]
        except (TaxError, BillingValidationError):
            return False
        return True


__all__ = [
    "Tax",
    "TaxBreakdown",
    "TaxTable",
]
