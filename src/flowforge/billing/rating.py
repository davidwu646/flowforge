"""Usage rating: aggregation, pricing lines, discounts, coupons, and tax order."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, localcontext
from enum import StrEnum

from .errors import (
    BillingValidationError,
    CouponError,
    CurrencyMismatchError,
    InvalidDiscountError,
    RatingError,
    ensure_utc,
    utc_now,
    validate_identifier,
)
from .money import (
    DEFAULT_ROUNDING,
    Currency,
    Money,
    ensure_decimal,
    validate_rounding,
)
from .plans import PricingPlan
from .tax import Tax, TaxBreakdown


class LineKind(StrEnum):
    """Kinds of lines produced by the rating engine."""

    FIXED = "fixed"
    USAGE = "usage"
    DISCOUNT = "discount"


class DiscountKind(StrEnum):
    """Kinds of applied discounts."""

    PERCENTAGE = "percentage"
    FIXED = "fixed"
    COUPON = "coupon"


@dataclass(frozen=True, slots=True)
class UsageRecord:
    """One immutable usage record to be rated."""

    record_id: str
    account_id: str
    metric: str
    quantity: Decimal
    occurred_at: datetime
    unit: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.record_id, field_name="record_id")
        validate_identifier(self.account_id, field_name="account_id")
        validate_identifier(self.metric, field_name="metric")
        quantity = ensure_decimal(self.quantity, field_name="quantity")
        if quantity < 0:
            raise BillingValidationError(
                "usage quantity must be non-negative",
                details={"field": "quantity", "value": str(quantity)},
            )
        occurred = ensure_utc(self.occurred_at, field_name="occurred_at")
        if self.unit is not None:
            if not isinstance(self.unit, str) or not self.unit.strip() or len(self.unit) > 32:
                raise BillingValidationError(
                    "unit must be a non-empty string of at most 32 characters",
                    details={"field": "unit"},
                )
        object.__setattr__(self, "quantity", quantity)
        object.__setattr__(self, "occurred_at", occurred)


@dataclass(frozen=True, slots=True)
class UsageAggregate:
    """Aggregated quantity and record count for one metric."""

    metric: str
    quantity: Decimal
    record_count: int


@dataclass(frozen=True, slots=True)
class MetricCharge:
    """Rated usage charge for one metric."""

    metric: str
    quantity: Decimal
    record_count: int
    charge: Money


@dataclass(frozen=True, slots=True)
class LineItem:
    """One fixed, usage, or discount line produced by rating."""

    description: str
    amount: Money
    kind: LineKind
    metric: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    record_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.description, str) or not self.description.strip():
            raise BillingValidationError(
                "line description must be a non-empty string",
                details={"field": "description"},
            )
        if not isinstance(self.amount, Money):
            raise BillingValidationError("line amount must be Money")
        if not isinstance(self.kind, LineKind):
            try:
                kind = LineKind(self.kind)
            except (ValueError, TypeError):
                raise BillingValidationError(
                    "line kind is not supported",
                    details={"allowed": [member.value for member in LineKind]},
                ) from None
            object.__setattr__(self, "kind", kind)
        if self.quantity is not None:
            quantity = ensure_decimal(self.quantity, field_name="quantity")
            if quantity < 0:
                raise BillingValidationError("line quantity must be non-negative")
            object.__setattr__(self, "quantity", quantity)
        if self.unit_price is not None:
            unit_price = ensure_decimal(self.unit_price, field_name="unit_price")
            if unit_price < 0:
                raise BillingValidationError("line unit_price must be non-negative")
            object.__setattr__(self, "unit_price", unit_price)
        object.__setattr__(self, "record_ids", tuple(self.record_ids))
        if self.kind is LineKind.DISCOUNT and self.amount.is_positive:
            raise BillingValidationError("discount lines must have a non-positive amount")
        if self.kind is not LineKind.DISCOUNT and self.amount.is_negative:
            raise BillingValidationError("charge lines must have a non-negative amount")


@dataclass(frozen=True, slots=True)
class PercentageDiscount:
    """A percentage discount applied to the running subtotal."""

    percent: Decimal
    label: str = "Percentage discount"
    max_amount: Money | None = None

    def __post_init__(self) -> None:
        percent = ensure_decimal(self.percent, field_name="percent")
        if percent < 0 or percent > 100:
            raise InvalidDiscountError(
                "discount percent must be between 0 and 100",
                details={"field": "percent", "value": str(percent)},
            )
        if not isinstance(self.label, str) or not self.label.strip():
            raise InvalidDiscountError("discount label must be a non-empty string")
        if self.max_amount is not None:
            if not isinstance(self.max_amount, Money) or self.max_amount.is_negative:
                raise InvalidDiscountError("max_amount must be a non-negative Money")
        object.__setattr__(self, "percent", percent)

    def discount_for(self, subtotal: Money, *, rounding: str = DEFAULT_ROUNDING) -> Money:
        mode = validate_rounding(rounding)
        if not isinstance(subtotal, Money):
            raise BillingValidationError("subtotal must be Money")
        if subtotal.is_negative:
            raise BillingValidationError("subtotal must be non-negative")
        with localcontext() as context:
            context.prec = 50
            raw = subtotal.amount * self.percent / Decimal("100")
        result = Money(raw, subtotal.currency, rounding=mode)
        if self.max_amount is not None:
            if self.max_amount.currency != subtotal.currency:
                raise CurrencyMismatchError(
                    expected=subtotal.currency.code,
                    actual=self.max_amount.currency.code,
                    operation="percentage discount cap",
                )
            if result > self.max_amount:
                result = self.max_amount
        if result > subtotal:
            result = subtotal
        return result


@dataclass(frozen=True, slots=True)
class FixedDiscount:
    """A fixed monetary discount clamped to the running subtotal."""

    amount: Money
    label: str = "Fixed discount"

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Money) or self.amount.is_negative:
            raise InvalidDiscountError("fixed discount amount must be a non-negative Money")
        if not isinstance(self.label, str) or not self.label.strip():
            raise InvalidDiscountError("discount label must be a non-empty string")

    def discount_for(self, subtotal: Money, *, rounding: str = DEFAULT_ROUNDING) -> Money:
        validate_rounding(rounding)
        if not isinstance(subtotal, Money):
            raise BillingValidationError("subtotal must be Money")
        if subtotal.is_negative:
            raise BillingValidationError("subtotal must be non-negative")
        if self.amount.currency != subtotal.currency:
            raise CurrencyMismatchError(
                expected=subtotal.currency.code,
                actual=self.amount.currency.code,
                operation="fixed discount",
            )
        return self.amount if self.amount <= subtotal else subtotal


Discount = PercentageDiscount | FixedDiscount


@dataclass(frozen=True, slots=True)
class Coupon:
    """An immutable coupon; :meth:`redeem` returns a new coupon with usage counted."""

    code: str
    discount: Discount
    expires_at: datetime | None = None
    min_subtotal: Money | None = None
    max_uses: int | None = None
    used_count: int = 0
    active: bool = True

    def __post_init__(self) -> None:
        validate_identifier(self.code, field_name="coupon code")
        if not isinstance(self.discount, (PercentageDiscount, FixedDiscount)):
            raise InvalidDiscountError("coupon discount must be a percentage or fixed discount")
        if self.expires_at is not None:
            object.__setattr__(
                self,
                "expires_at",
                ensure_utc(self.expires_at, field_name="expires_at"),
            )
        if self.min_subtotal is not None:
            if not isinstance(self.min_subtotal, Money) or self.min_subtotal.is_negative:
                raise InvalidDiscountError("min_subtotal must be a non-negative Money")
        if self.max_uses is not None:
            if isinstance(self.max_uses, bool) or not isinstance(self.max_uses, int) or self.max_uses < 1:
                raise InvalidDiscountError("max_uses must be a positive integer")
        if isinstance(self.used_count, bool) or not isinstance(self.used_count, int) or self.used_count < 0:
            raise InvalidDiscountError("used_count must be a non-negative integer")
        if self.max_uses is not None and self.used_count > self.max_uses:
            raise InvalidDiscountError("used_count must not exceed max_uses")
        if not isinstance(self.active, bool):
            raise InvalidDiscountError("active must be a boolean")

    def is_expired(self, *, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        moment = ensure_utc(now, field_name="now") if now is not None else utc_now()
        return moment >= self.expires_at

    def is_available(self, *, now: datetime | None = None) -> bool:
        if not self.active or self.is_expired(now=now):
            return False
        return self.max_uses is None or self.used_count < self.max_uses

    def validate_for(self, subtotal: Money, *, now: datetime | None = None) -> None:
        if not isinstance(subtotal, Money) or subtotal.is_negative:
            raise BillingValidationError("subtotal must be a non-negative Money")
        moment = ensure_utc(now, field_name="now") if now is not None else utc_now()
        if not self.active:
            raise CouponError(self.code, reason="inactive")
        if self.expires_at is not None and moment >= self.expires_at:
            raise CouponError(
                self.code,
                reason="expired",
                details={"expires_at": self.expires_at.isoformat()},
            )
        if self.max_uses is not None and self.used_count >= self.max_uses:
            raise CouponError(
                self.code,
                reason="usage_limit_reached",
                details={"max_uses": self.max_uses, "used_count": self.used_count},
            )
        if self.min_subtotal is not None:
            if self.min_subtotal.currency != subtotal.currency:
                raise CurrencyMismatchError(
                    expected=subtotal.currency.code,
                    actual=self.min_subtotal.currency.code,
                    operation="coupon minimum subtotal",
                )
            if subtotal < self.min_subtotal:
                raise CouponError(
                    self.code,
                    reason="minimum_subtotal_not_met",
                    details={
                        "min_subtotal": format(self.min_subtotal.amount, "f"),
                        "subtotal": format(subtotal.amount, "f"),
                    },
                )

    def discount_for(
        self,
        subtotal: Money,
        *,
        now: datetime | None = None,
        rounding: str = DEFAULT_ROUNDING,
    ) -> Money:
        self.validate_for(subtotal, now=now)
        return self.discount.discount_for(subtotal, rounding=rounding)

    def redeem(
        self,
        subtotal: Money,
        *,
        now: datetime | None = None,
        rounding: str = DEFAULT_ROUNDING,
    ) -> tuple[Coupon, Money]:
        self.validate_for(subtotal, now=now)
        amount = self.discount.discount_for(subtotal, rounding=rounding)
        return replace(self, used_count=self.used_count + 1), amount


@dataclass(frozen=True, slots=True)
class AppliedDiscount:
    """A discount actually applied during rating."""

    kind: DiscountKind
    label: str
    amount: Money
    percent: Decimal | None = None
    code: str | None = None


@dataclass(frozen=True, slots=True)
class RatingResult:
    """Rated invoice-ready lines with discount and tax totals."""

    account_id: str | None
    plan_id: str
    currency: Currency
    lines: tuple[LineItem, ...]
    metrics: tuple[MetricCharge, ...]
    subtotal: Money
    discounts: tuple[AppliedDiscount, ...]
    discount_total: Money
    discounted_subtotal: Money
    tax_breakdown: TaxBreakdown | None
    tax_total: Money
    total: Money
    record_count: int

    @property
    def charge_lines(self) -> tuple[LineItem, ...]:
        return tuple(line for line in self.lines if line.kind is not LineKind.DISCOUNT)

    @property
    def discount_lines(self) -> tuple[LineItem, ...]:
        return tuple(line for line in self.lines if line.kind is LineKind.DISCOUNT)

    @property
    def net_total(self) -> Money:
        if self.tax_breakdown is not None:
            return self.tax_breakdown.net
        return self.discounted_subtotal


class RatingEngine:
    """Rates usage records against a pricing plan in a deterministic order."""

    def __init__(self, *, rounding: str = DEFAULT_ROUNDING) -> None:
        self._rounding = validate_rounding(rounding)

    @property
    def rounding(self) -> str:
        return self._rounding

    def aggregate(self, records: Iterable[UsageRecord]) -> tuple[UsageAggregate, ...]:
        """Aggregate usage records by metric in sorted metric order."""

        quantities: dict[str, Decimal] = {}
        counts: dict[str, int] = {}
        for record in records:
            if not isinstance(record, UsageRecord):
                raise RatingError(
                    "records must contain UsageRecord instances",
                    details={"value_type": type(record).__name__},
                )
            quantities[record.metric] = quantities.get(record.metric, Decimal("0")) + record.quantity
            counts[record.metric] = counts.get(record.metric, 0) + 1
        return tuple(
            UsageAggregate(metric=metric, quantity=quantities[metric], record_count=counts[metric])
            for metric in sorted(quantities)
        )

    def rate(
        self,
        plan: PricingPlan,
        records: Iterable[UsageRecord],
        *,
        account_id: str | None = None,
        discounts: Iterable[Discount] = (),
        coupon: Coupon | None = None,
        tax: Tax | None = None,
        tax_inclusive: bool = False,
        now: datetime | None = None,
        rounding: str | None = None,
    ) -> RatingResult:
        """Rate usage records against *plan* into fixed, usage, and discount lines."""

        if not isinstance(plan, PricingPlan):
            raise RatingError("plan must be a PricingPlan")
        materialized = tuple(records)
        for record in materialized:
            if not isinstance(record, UsageRecord):
                raise RatingError(
                    "records must contain UsageRecord instances",
                    details={"value_type": type(record).__name__},
                )
        record_account = materialized[0].account_id if materialized else None
        for record in materialized[1:]:
            if record.account_id != record_account:
                raise RatingError(
                    "all usage records must belong to the same account",
                    details={"account_id": record_account, "conflicting": record.account_id},
                )
        if account_id is not None:
            validate_identifier(account_id, field_name="account_id")
            if record_account is not None and account_id != record_account:
                raise RatingError(
                    "account_id does not match the usage records",
                    details={"account_id": account_id, "record_account_id": record_account},
                )
        resolved_account = account_id if account_id is not None else record_account
        ids_by_metric: dict[str, list[str]] = {}
        for record in materialized:
            ids_by_metric.setdefault(record.metric, []).append(record.record_id)
        aggregates = self.aggregate(materialized)
        record_ids = {metric: tuple(ids) for metric, ids in ids_by_metric.items()}
        return self._rate_aggregates(
            plan,
            aggregates,
            account_id=resolved_account,
            record_ids=record_ids,
            record_count=len(materialized),
            discounts=discounts,
            coupon=coupon,
            tax=tax,
            tax_inclusive=tax_inclusive,
            now=now,
            rounding=rounding,
        )

    def rate_aggregated(
        self,
        plan: PricingPlan,
        usage: Mapping[str, Decimal | int | str],
        *,
        account_id: str | None = None,
        discounts: Iterable[Discount] = (),
        coupon: Coupon | None = None,
        tax: Tax | None = None,
        tax_inclusive: bool = False,
        now: datetime | None = None,
        rounding: str | None = None,
    ) -> RatingResult:
        """Rate pre-aggregated usage quantities keyed by metric."""

        if not isinstance(plan, PricingPlan):
            raise RatingError("plan must be a PricingPlan")
        if not isinstance(usage, Mapping):
            raise RatingError("usage must be a mapping of metric to quantity")
        if account_id is not None:
            validate_identifier(account_id, field_name="account_id")
        aggregates: list[UsageAggregate] = []
        for metric in sorted(usage):
            validate_identifier(metric, field_name="metric")
            quantity = ensure_decimal(usage[metric], field_name="quantity")
            if quantity < 0:
                raise BillingValidationError(
                    "usage quantity must be non-negative",
                    details={"metric": metric, "value": str(quantity)},
                )
            aggregates.append(UsageAggregate(metric=metric, quantity=quantity, record_count=0))
        return self._rate_aggregates(
            plan,
            tuple(aggregates),
            account_id=account_id,
            record_ids={},
            record_count=0,
            discounts=discounts,
            coupon=coupon,
            tax=tax,
            tax_inclusive=tax_inclusive,
            now=now,
            rounding=rounding,
        )

    def _rate_aggregates(
        self,
        plan: PricingPlan,
        aggregates: tuple[UsageAggregate, ...],
        *,
        account_id: str | None,
        record_ids: Mapping[str, tuple[str, ...]],
        record_count: int,
        discounts: Iterable[Discount],
        coupon: Coupon | None,
        tax: Tax | None,
        tax_inclusive: bool,
        now: datetime | None,
        rounding: str | None,
    ) -> RatingResult:
        mode = validate_rounding(self._rounding if rounding is None else rounding)
        moment = ensure_utc(now, field_name="now") if now is not None else utc_now()
        if not isinstance(tax_inclusive, bool):
            raise BillingValidationError("tax_inclusive must be a boolean")
        currency = plan.currency
        zero = Money.zero(currency)
        lines: list[LineItem] = []
        fixed = Money(plan.fixed_fee, currency, rounding=mode)
        subtotal = fixed
        if fixed.is_positive:
            lines.append(
                LineItem(
                    description=f"{plan.name} fixed fee",
                    amount=fixed,
                    kind=LineKind.FIXED,
                )
            )
        metrics: list[MetricCharge] = []
        for aggregate in aggregates:
            usage = plan.usage_charge(aggregate.quantity, rounding=mode)
            lines.append(
                LineItem(
                    description=f"{plan.name} usage: {aggregate.metric}",
                    amount=usage,
                    kind=LineKind.USAGE,
                    metric=aggregate.metric,
                    quantity=aggregate.quantity,
                    unit_price=plan.unit_price,
                    record_ids=record_ids.get(aggregate.metric, ()),
                )
            )
            metrics.append(
                MetricCharge(
                    metric=aggregate.metric,
                    quantity=aggregate.quantity,
                    record_count=aggregate.record_count,
                    charge=usage,
                )
            )
            subtotal = subtotal + usage
        discount_list = tuple(discounts)
        for discount in discount_list:
            if not isinstance(discount, (PercentageDiscount, FixedDiscount)):
                raise InvalidDiscountError("discounts must be percentage or fixed discounts")
        running = subtotal
        applied: list[AppliedDiscount] = []
        discount_total = zero
        for discount in discount_list:
            amount = discount.discount_for(running, rounding=mode)
            kind = (
                DiscountKind.PERCENTAGE
                if isinstance(discount, PercentageDiscount)
                else DiscountKind.FIXED
            )
            applied.append(
                AppliedDiscount(
                    kind=kind,
                    label=discount.label,
                    amount=amount,
                    percent=discount.percent if isinstance(discount, PercentageDiscount) else None,
                )
            )
            if amount.is_positive:
                lines.append(
                    LineItem(
                        description=discount.label,
                        amount=-amount,
                        kind=LineKind.DISCOUNT,
                    )
                )
            running = running - amount
            discount_total = discount_total + amount
        if coupon is not None:
            if not isinstance(coupon, Coupon):
                raise InvalidDiscountError("coupon must be a Coupon instance")
            coupon.validate_for(subtotal, now=moment)
            amount = coupon.discount.discount_for(running, rounding=mode)
            applied.append(
                AppliedDiscount(
                    kind=DiscountKind.COUPON,
                    label=f"Coupon {coupon.code}",
                    amount=amount,
                    percent=(
                        coupon.discount.percent
                        if isinstance(coupon.discount, PercentageDiscount)
                        else None
                    ),
                    code=coupon.code,
                )
            )
            if amount.is_positive:
                lines.append(
                    LineItem(
                        description=f"Coupon {coupon.code}",
                        amount=-amount,
                        kind=LineKind.DISCOUNT,
                    )
                )
            running = running - amount
            discount_total = discount_total + amount
        discounted_subtotal = running
        tax_breakdown: TaxBreakdown | None = None
        tax_total = zero
        total = discounted_subtotal
        if tax is not None:
            if not isinstance(tax, Tax):
                raise BillingValidationError("tax must be a Tax instance")
            tax_breakdown = tax.apply(discounted_subtotal, inclusive=tax_inclusive, rounding=mode)
            tax_total = tax_breakdown.tax
            total = tax_breakdown.gross
        return RatingResult(
            account_id=account_id,
            plan_id=plan.plan_id,
            currency=currency,
            lines=tuple(lines),
            metrics=tuple(metrics),
            subtotal=subtotal,
            discounts=tuple(applied),
            discount_total=discount_total,
            discounted_subtotal=discounted_subtotal,
            tax_breakdown=tax_breakdown,
            tax_total=tax_total,
            total=total,
            record_count=record_count,
        )


__all__ = [
    "AppliedDiscount", "Coupon", "Discount", "DiscountKind", "FixedDiscount",
    "LineItem", "LineKind", "MetricCharge", "PercentageDiscount",
    "RatingEngine", "RatingResult", "UsageAggregate", "UsageRecord",
]
