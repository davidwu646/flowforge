"""Subscription billing periods, trials, and prorated plan changes."""

from __future__ import annotations

import calendar
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from enum import StrEnum

from .errors import (
    BillingValidationError,
    CurrencyMismatchError,
    ProrationError,
    SubscriptionValidationError,
    ensure_utc,
    utc_now,
    validate_identifier,
)
from .money import DEFAULT_ROUNDING, Money, validate_rounding
from .plans import PricingPlan


class BillingInterval(StrEnum):
    """Supported subscription billing intervals."""

    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    YEARLY = "yearly"

    @property
    def months(self) -> int:
        if self is BillingInterval.MONTHLY:
            return 1
        if self is BillingInterval.QUARTERLY:
            return 3
        return 12


def coerce_interval(value: BillingInterval | str) -> BillingInterval:
    """Coerce a string or enum member to :class:`BillingInterval`."""

    if isinstance(value, BillingInterval):
        return value
    if not isinstance(value, str):
        raise SubscriptionValidationError(
            "interval must be a BillingInterval or string",
            details={"field": "interval", "value_type": type(value).__name__},
        )
    try:
        return BillingInterval(value)
    except ValueError:
        raise SubscriptionValidationError(
            "interval is not supported",
            details={"field": "interval", "allowed": [m.value for m in BillingInterval]},
        ) from None


def _coerce_date(value: date | datetime, *, field_name: str) -> date:
    if isinstance(value, datetime):
        return ensure_utc(value, field_name=field_name).date()
    if isinstance(value, date):
        return value
    raise SubscriptionValidationError(
        f"{field_name} must be a date or datetime",
        details={"field": field_name, "value_type": type(value).__name__},
    )


def add_months(value: date | datetime, months: int) -> date:
    """Add calendar months, clamping the day to the target month's last day."""

    if isinstance(months, bool) or not isinstance(months, int):
        raise SubscriptionValidationError("months must be an integer")
    base = _coerce_date(value, field_name="value")
    month_index = base.year * 12 + (base.month - 1) + months
    year, zero_based_month = divmod(month_index, 12)
    month = zero_based_month + 1
    if not 1 <= year <= 9999:
        raise SubscriptionValidationError(
            "resulting year is out of range",
            details={"year": year},
        )
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(base.day, last_day))


def advance_period(start: date | datetime, interval: BillingInterval | str) -> date:
    """Advance a period start by one billing interval."""

    return add_months(start, coerce_interval(interval).months)


def prorate_amount(
    amount: Money,
    remaining_days: int,
    total_days: int,
    *,
    rounding: str = DEFAULT_ROUNDING,
) -> Money:
    """Prorate a monetary amount by ``remaining_days / total_days``."""

    mode = validate_rounding(rounding)
    if not isinstance(amount, Money):
        raise BillingValidationError("amount must be Money")
    if isinstance(remaining_days, bool) or not isinstance(remaining_days, int):
        raise SubscriptionValidationError("remaining_days must be an integer")
    if isinstance(total_days, bool) or not isinstance(total_days, int):
        raise SubscriptionValidationError("total_days must be an integer")
    if total_days <= 0:
        raise SubscriptionValidationError("total_days must be greater than zero")
    if remaining_days < 0 or remaining_days > total_days:
        raise SubscriptionValidationError(
            "remaining_days must be between zero and total_days",
            details={"remaining_days": remaining_days, "total_days": total_days},
        )
    with localcontext() as context:
        context.prec = 50
        raw = amount.amount * Decimal(remaining_days) / Decimal(total_days)
    return Money(raw, amount.currency, rounding=mode)


@dataclass(frozen=True, slots=True)
class ProrationResult:
    """Credit for the old plan and charge for the new plan on a plan change."""

    subscription_id: str
    account_id: str
    as_of: date
    old_plan: PricingPlan
    new_plan: PricingPlan
    period_start: date
    period_end: date
    total_days: int
    remaining_days: int
    old_plan_credit: Money
    new_plan_charge: Money
    net_amount: Money
    is_upgrade: bool
    is_downgrade: bool
    is_trial: bool
    rounding: str = DEFAULT_ROUNDING

    def __post_init__(self) -> None:
        validate_identifier(self.subscription_id, field_name="subscription_id")
        validate_identifier(self.account_id, field_name="account_id")
        if not isinstance(self.old_plan, PricingPlan) or not isinstance(self.new_plan, PricingPlan):
            raise ProrationError("old_plan and new_plan must be PricingPlan instances")
        if self.total_days <= 0 or not 0 <= self.remaining_days <= self.total_days:
            raise ProrationError("invalid proration day counts")
        if not (self.old_plan_credit.currency == self.new_plan_charge.currency == self.net_amount.currency):
            raise CurrencyMismatchError(
                expected=self.old_plan_credit.currency.code,
                actual=self.net_amount.currency.code,
                operation="proration result",
            )
        if self.new_plan_charge - self.old_plan_credit != self.net_amount:
            raise ProrationError("proration net amount must equal new charge minus old credit")
        for flag in (self.is_upgrade, self.is_downgrade, self.is_trial):
            if not isinstance(flag, bool):
                raise ProrationError("proration flags must be booleans")
        validate_rounding(self.rounding)

    @property
    def amount_due(self) -> Money:
        return self.net_amount if self.net_amount.is_positive else Money.zero(self.net_amount.currency)

    @property
    def credit_due(self) -> Money:
        return -self.net_amount if self.net_amount.is_negative else Money.zero(self.net_amount.currency)


@dataclass(frozen=True, slots=True)
class Subscription:
    """An immutable subscription period with optional trial end and plan changes."""

    subscription_id: str
    account_id: str
    plan: PricingPlan
    period_start: date
    period_end: date
    interval: BillingInterval = BillingInterval.MONTHLY
    trial_end: date | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.subscription_id, field_name="subscription_id")
        validate_identifier(self.account_id, field_name="account_id")
        if not isinstance(self.plan, PricingPlan):
            raise SubscriptionValidationError("plan must be a PricingPlan")
        start = _coerce_date(self.period_start, field_name="period_start")
        end = _coerce_date(self.period_end, field_name="period_end")
        if end <= start:
            raise SubscriptionValidationError(
                "period_end must be after period_start",
                details={"period_start": start.isoformat(), "period_end": end.isoformat()},
            )
        interval = coerce_interval(self.interval)
        trial: date | None = None
        if self.trial_end is not None:
            trial = _coerce_date(self.trial_end, field_name="trial_end")
            if trial <= start:
                raise SubscriptionValidationError("trial_end must be after period_start")
        object.__setattr__(self, "period_start", start)
        object.__setattr__(self, "period_end", end)
        object.__setattr__(self, "interval", interval)
        object.__setattr__(self, "trial_end", trial)

    @classmethod
    def create(
        cls,
        subscription_id: str,
        account_id: str,
        plan: PricingPlan,
        start_date: date | datetime,
        *,
        interval: BillingInterval | str = BillingInterval.MONTHLY,
        trial_days: int = 0,
    ) -> Subscription:
        """Create a subscription with its first billing period and optional trial."""

        if isinstance(trial_days, bool) or not isinstance(trial_days, int) or trial_days < 0:
            raise SubscriptionValidationError("trial_days must be a non-negative integer")
        start = _coerce_date(start_date, field_name="start_date")
        end = advance_period(start, interval)
        trial_end = start + timedelta(days=trial_days) if trial_days > 0 else None
        return cls(
            subscription_id=subscription_id,
            account_id=account_id,
            plan=plan,
            period_start=start,
            period_end=end,
            interval=coerce_interval(interval),
            trial_end=trial_end,
        )

    @property
    def period_days(self) -> int:
        return (self.period_end - self.period_start).days

    @property
    def trial_days(self) -> int:
        return 0 if self.trial_end is None else (self.trial_end - self.period_start).days

    @property
    def billing_start(self) -> date:
        if self.trial_end is not None and self.trial_end > self.period_start:
            return self.trial_end
        return self.period_start

    def contains(self, as_of: date | datetime) -> bool:
        """Return whether *as_of* falls in ``[period_start, period_end)``."""

        moment = _coerce_date(as_of, field_name="as_of")
        return self.period_start <= moment < self.period_end

    def is_trialing(self, as_of: date | datetime | None = None) -> bool:
        """Return whether *as_of* is within the trial window."""

        moment = _coerce_date(as_of, field_name="as_of") if as_of is not None else utc_now().date()
        return (
            self.trial_end is not None
            and self.period_start <= moment < self.trial_end
        )

    def trial_remaining_days(self, as_of: date | datetime | None = None) -> int:
        """Return remaining trial days at *as_of*, or zero outside the trial."""

        moment = _coerce_date(as_of, field_name="as_of") if as_of is not None else utc_now().date()
        if self.trial_end is None or not (self.period_start <= moment < self.trial_end):
            return 0
        return (self.trial_end - moment).days

    def next_period(self) -> Subscription:
        """Return a copy advanced to the next billing period."""

        new_start = self.period_end
        new_end = advance_period(new_start, self.interval)
        return Subscription(
            subscription_id=self.subscription_id,
            account_id=self.account_id,
            plan=self.plan,
            period_start=new_start,
            period_end=new_end,
            interval=self.interval,
            trial_end=self.trial_end,
        )

    def renew(self) -> Subscription:
        """Alias for :meth:`next_period`."""

        return self.next_period()

    def prorate_change(
        self,
        new_plan: PricingPlan,
        *,
        as_of: date | datetime | None = None,
        rounding: str = DEFAULT_ROUNDING,
    ) -> ProrationResult:
        """Prorate an upgrade or downgrade for the remainder of the period."""

        if not isinstance(new_plan, PricingPlan):
            raise ProrationError("new_plan must be a PricingPlan")
        mode = validate_rounding(rounding)
        if new_plan.currency != self.plan.currency:
            raise CurrencyMismatchError(
                expected=self.plan.currency.code,
                actual=new_plan.currency.code,
                operation="plan change",
            )
        moment = _coerce_date(as_of, field_name="as_of") if as_of is not None else utc_now().date()
        if moment < self.period_start or moment > self.period_end:
            raise ProrationError(
                "as_of must fall within the current billing period",
                details={
                    "as_of": moment.isoformat(),
                    "period_start": self.period_start.isoformat(),
                    "period_end": self.period_end.isoformat(),
                },
            )
        total_days = self.period_days
        trialing = self.is_trialing(moment)
        effective = self.trial_end if trialing and self.trial_end is not None and self.trial_end > moment else moment
        remaining_days = max(0, (self.period_end - effective).days)
        if trialing:
            old_credit = Money.zero(self.plan.currency)
        else:
            old_credit = prorate_amount(
                self.plan.recurring_charge,
                remaining_days,
                total_days,
                rounding=mode,
            )
        new_charge = prorate_amount(
            new_plan.recurring_charge,
            remaining_days,
            total_days,
            rounding=mode,
        )
        return ProrationResult(
            subscription_id=self.subscription_id,
            account_id=self.account_id,
            as_of=moment,
            old_plan=self.plan,
            new_plan=new_plan,
            period_start=self.period_start,
            period_end=self.period_end,
            total_days=total_days,
            remaining_days=remaining_days,
            old_plan_credit=old_credit,
            new_plan_charge=new_charge,
            net_amount=new_charge - old_credit,
            is_upgrade=new_plan.fixed_fee > self.plan.fixed_fee,
            is_downgrade=new_plan.fixed_fee < self.plan.fixed_fee,
            is_trial=trialing,
            rounding=mode,
        )

    def change_plan(
        self,
        new_plan: PricingPlan,
        *,
        as_of: date | datetime | None = None,
        rounding: str = DEFAULT_ROUNDING,
    ) -> tuple[Subscription, ProrationResult]:
        """Return the updated subscription and its proration result."""

        result = self.prorate_change(new_plan, as_of=as_of, rounding=rounding)
        return replace(self, plan=new_plan), result


__all__ = [
    "BillingInterval",
    "ProrationResult",
    "Subscription",
    "add_months",
    "advance_period",
    "coerce_interval",
    "prorate_amount",
]
