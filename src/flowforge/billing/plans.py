"""Pricing plans, graduated usage tiers, free allowances, and plan charges."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from .errors import BillingValidationError, PricingPlanError, validate_identifier
from .money import (
    DEFAULT_ROUNDING,
    Currency,
    Money,
    ensure_decimal,
    resolve_currency,
    validate_rounding,
)


class PricingModel(StrEnum):
    """Supported usage pricing models."""

    PER_UNIT = "per_unit"
    TIERED = "tiered"


def _coerce_pricing_model(value: PricingModel | str) -> PricingModel:
    if isinstance(value, PricingModel):
        return value
    if not isinstance(value, str):
        raise PricingPlanError(
            "pricing_model must be a PricingModel or string",
            details={"field": "pricing_model", "value_type": type(value).__name__},
        )
    try:
        return PricingModel(value)
    except (ValueError, TypeError):
        raise PricingPlanError(
            "pricing_model is not supported",
            details={"field": "pricing_model", "allowed": [m.value for m in PricingModel]},
        ) from None


def _non_negative_decimal(value: Decimal | int | str, *, field_name: str) -> Decimal:
    normalized = ensure_decimal(value, field_name=field_name)
    if normalized < 0:
        raise PricingPlanError(
            f"{field_name} must be non-negative",
            details={"field": field_name, "value": str(normalized)},
        )
    return normalized


@dataclass(frozen=True, slots=True)
class PricingTier:
    """One graduated tier; ``up_to`` is the cumulative upper bound."""

    up_to: Decimal | None
    unit_price: Decimal
    flat_fee: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        if self.up_to is not None:
            upper = ensure_decimal(self.up_to, field_name="up_to")
            if upper <= 0:
                raise PricingPlanError(
                    "tier up_to must be greater than zero",
                    details={"field": "up_to", "value": str(upper)},
                )
            object.__setattr__(self, "up_to", upper)
        unit_price = _non_negative_decimal(self.unit_price, field_name="unit_price")
        flat_fee = _non_negative_decimal(self.flat_fee, field_name="flat_fee")
        object.__setattr__(self, "unit_price", unit_price)
        object.__setattr__(self, "flat_fee", flat_fee)

    @property
    def is_unbounded(self) -> bool:
        return self.up_to is None


@dataclass(frozen=True, slots=True)
class TierCharge:
    """Priced quantity allocated to one tier."""

    tier_index: int
    up_to: Decimal | None
    quantity: Decimal
    unit_price: Decimal
    unit_amount: Money
    flat_fee: Money
    amount: Money


@dataclass(frozen=True, slots=True)
class PlanCharge:
    """Complete fixed-plus-usage charge for a plan and quantity."""

    plan_id: str
    currency: Currency
    fixed_fee: Money
    usage_charge: Money
    total: Money
    quantity: Decimal
    included_quantity: Decimal
    chargeable_quantity: Decimal
    tier_charges: tuple[TierCharge, ...] = ()


@dataclass(frozen=True, slots=True)
class PricingPlan:
    """A fixed recurring fee plus per-unit or graduated tiered usage pricing."""

    plan_id: str
    name: str
    pricing_model: PricingModel = PricingModel.PER_UNIT
    currency: Currency = resolve_currency("USD")
    fixed_fee: Decimal = Decimal("0")
    included_quantity: Decimal = Decimal("0")
    unit_price: Decimal | None = None
    tiers: tuple[PricingTier, ...] = ()

    def __post_init__(self) -> None:
        validate_identifier(self.plan_id, field_name="plan_id")
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 200:
            raise PricingPlanError(
                "plan name must be a non-empty string of at most 200 characters",
                details={"field": "name"},
            )
        model = _coerce_pricing_model(self.pricing_model)
        currency = resolve_currency(self.currency)
        fixed_fee = _non_negative_decimal(self.fixed_fee, field_name="fixed_fee")
        included = _non_negative_decimal(self.included_quantity, field_name="included_quantity")
        raw_tiers = tuple(self.tiers)
        for tier in raw_tiers:
            if not isinstance(tier, PricingTier):
                raise PricingPlanError(
                    "tiers must contain PricingTier instances",
                    details={"value_type": type(tier).__name__},
                )
        if model is PricingModel.PER_UNIT:
            if raw_tiers:
                raise PricingPlanError(
                    "per-unit plans must not define tiers",
                    details={"field": "tiers"},
                )
            if self.unit_price is None:
                raise PricingPlanError(
                    "per-unit plans require unit_price",
                    details={"field": "unit_price"},
                )
            unit_price: Decimal | None = _non_negative_decimal(self.unit_price, field_name="unit_price")
        else:
            if self.unit_price is not None:
                raise PricingPlanError(
                    "tiered plans must not define unit_price",
                    details={"field": "unit_price"},
                )
            if not raw_tiers:
                raise PricingPlanError(
                    "tiered plans require at least one tier",
                    details={"field": "tiers"},
                )
            previous: Decimal | None = None
            for index, tier in enumerate(raw_tiers):
                is_last = index == len(raw_tiers) - 1
                if is_last:
                    if tier.up_to is not None:
                        raise PricingPlanError(
                            "the final tier must be unbounded (up_to=None)",
                            details={"tier_index": index},
                        )
                else:
                    if tier.up_to is None:
                        raise PricingPlanError(
                            "only the final tier may be unbounded",
                            details={"tier_index": index},
                        )
                    if previous is not None and tier.up_to <= previous:
                        raise PricingPlanError(
                            "tier boundaries must be strictly increasing",
                            details={
                                "tier_index": index,
                                "previous": str(previous),
                                "up_to": str(tier.up_to),
                            },
                        )
                    previous = tier.up_to
            unit_price = None
        object.__setattr__(self, "pricing_model", model)
        object.__setattr__(self, "currency", currency)
        object.__setattr__(self, "fixed_fee", fixed_fee)
        object.__setattr__(self, "included_quantity", included)
        object.__setattr__(self, "unit_price", unit_price)
        object.__setattr__(self, "tiers", raw_tiers)

    @classmethod
    def per_unit(
        cls,
        plan_id: str,
        name: str,
        unit_price: Decimal | int | str,
        *,
        currency: Currency | str = "USD",
        fixed_fee: Decimal | int | str = "0",
        included_quantity: Decimal | int | str = "0",
    ) -> PricingPlan:
        """Build a per-unit pricing plan."""

        return cls(
            plan_id=plan_id,
            name=name,
            pricing_model=PricingModel.PER_UNIT,
            currency=resolve_currency(currency),
            fixed_fee=fixed_fee,
            included_quantity=included_quantity,
            unit_price=unit_price,
        )

    @classmethod
    def tiered(
        cls,
        plan_id: str,
        name: str,
        tiers: Iterable[PricingTier],
        *,
        currency: Currency | str = "USD",
        fixed_fee: Decimal | int | str = "0",
        included_quantity: Decimal | int | str = "0",
    ) -> PricingPlan:
        """Build a graduated tiered pricing plan."""

        return cls(
            plan_id=plan_id,
            name=name,
            pricing_model=PricingModel.TIERED,
            currency=resolve_currency(currency),
            fixed_fee=fixed_fee,
            included_quantity=included_quantity,
            tiers=tuple(tiers),
        )

    @property
    def recurring_charge(self) -> Money:
        """Return the fixed recurring charge as money."""

        return Money(self.fixed_fee, self.currency)

    def chargeable_quantity(self, quantity: Decimal | int | str) -> Decimal:
        """Subtract the free allowance from a non-negative usage quantity."""

        normalized = ensure_decimal(quantity, field_name="quantity")
        if normalized < 0:
            raise PricingPlanError(
                "quantity must be non-negative",
                details={"field": "quantity", "value": str(normalized)},
            )
        return max(normalized - self.included_quantity, Decimal("0"))

    def tier_allocation(
        self,
        billable_quantity: Decimal | int | str,
    ) -> tuple[tuple[PricingTier, Decimal], ...]:
        """Allocate billable quantity across tiers using cumulative boundaries."""

        quantity = ensure_decimal(billable_quantity, field_name="billable_quantity")
        if quantity < 0:
            raise PricingPlanError(
                "billable_quantity must be non-negative",
                details={"field": "billable_quantity", "value": str(quantity)},
            )
        if self.pricing_model is PricingModel.PER_UNIT:
            assert self.unit_price is not None
            return ((PricingTier(up_to=None, unit_price=self.unit_price), quantity),)
        allocations: list[tuple[PricingTier, Decimal]] = []
        consumed = Decimal("0")
        remaining = quantity
        for tier in self.tiers:
            if tier.up_to is None:
                slice_quantity = remaining
            else:
                available = max(tier.up_to - consumed, Decimal("0"))
                slice_quantity = min(remaining, available)
            allocations.append((tier, slice_quantity))
            consumed += slice_quantity
            remaining -= slice_quantity
        return tuple(allocations)

    def calculate(
        self,
        quantity: Decimal | int | str,
        *,
        rounding: str = DEFAULT_ROUNDING,
    ) -> PlanCharge:
        """Calculate fixed and usage charges for a usage quantity."""

        mode = validate_rounding(rounding)
        normalized = ensure_decimal(quantity, field_name="quantity")
        if normalized < 0:
            raise PricingPlanError(
                "quantity must be non-negative",
                details={"field": "quantity", "value": str(normalized)},
            )
        chargeable = self.chargeable_quantity(normalized)
        zero = Money.zero(self.currency)
        fixed = Money(self.fixed_fee, self.currency, rounding=mode)
        allocations = self.tier_allocation(chargeable)
        tier_charges: list[TierCharge] = []
        usage = zero
        for index, (tier, allocated) in enumerate(allocations):
            if allocated > 0:
                unit_amount = Money(
                    allocated * tier.unit_price,
                    self.currency,
                    rounding=mode,
                )
                flat_fee = Money(tier.flat_fee, self.currency, rounding=mode)
                amount = unit_amount + flat_fee
            else:
                unit_amount = zero
                flat_fee = zero
                amount = zero
            tier_charges.append(
                TierCharge(
                    tier_index=index,
                    up_to=tier.up_to,
                    quantity=allocated,
                    unit_price=tier.unit_price,
                    unit_amount=unit_amount,
                    flat_fee=flat_fee,
                    amount=amount,
                )
            )
            usage = usage + amount
        return PlanCharge(
            plan_id=self.plan_id,
            currency=self.currency,
            fixed_fee=fixed,
            usage_charge=usage,
            total=fixed + usage,
            quantity=normalized,
            included_quantity=self.included_quantity,
            chargeable_quantity=chargeable,
            tier_charges=tuple(tier_charges),
        )

    def usage_charge(
        self,
        quantity: Decimal | int | str,
        *,
        rounding: str = DEFAULT_ROUNDING,
    ) -> Money:
        """Return only the usage portion of the plan charge."""

        return self.calculate(quantity, rounding=rounding).usage_charge

    def total_charge(
        self,
        quantity: Decimal | int | str,
        *,
        rounding: str = DEFAULT_ROUNDING,
    ) -> Money:
        """Return the fixed plus usage charge."""

        return self.calculate(quantity, rounding=rounding).total


__all__ = [
    "PlanCharge",
    "PricingModel",
    "PricingPlan",
    "PricingTier",
    "TierCharge",
]
