"""Tests for FlowForge billing subscriptions, trials, and proration."""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal

from flowforge.billing import (
    BillingInterval,
    BillingValidationError,
    CurrencyMismatchError,
    InvalidRoundingModeError,
    Money,
    ProrationError,
    ProrationResult,
    PricingPlan,
    Subscription,
    SubscriptionValidationError,
    add_months,
    advance_period,
    coerce_interval,
    prorate_amount,
)

UTC = timezone.utc


def plan(
    plan_id: str = "pro",
    fixed_fee: str = "29.00",
    unit_price: str = "0.10",
    currency: str = "USD",
) -> PricingPlan:
    return PricingPlan.per_unit(plan_id, plan_id.title(), unit_price, fixed_fee=fixed_fee, currency=currency)


class DateHelperTests(unittest.TestCase):
    def test_add_months_regular(self) -> None:
        self.assertEqual(add_months(date(2026, 1, 15), 1), date(2026, 2, 15))
        self.assertEqual(add_months(date(2026, 1, 15), 3), date(2026, 4, 15))
        self.assertEqual(add_months(date(2026, 1, 15), 12), date(2027, 1, 15))

    def test_add_months_clamps_to_month_end(self) -> None:
        self.assertEqual(add_months(date(2026, 1, 31), 1), date(2026, 2, 28))
        self.assertEqual(add_months(date(2024, 1, 31), 1), date(2024, 2, 29))
        self.assertEqual(add_months(date(2026, 1, 31), 3), date(2026, 4, 30))
        self.assertEqual(add_months(date(2026, 3, 31), 1), date(2026, 4, 30))

    def test_add_months_year_rollover_and_negative(self) -> None:
        self.assertEqual(add_months(date(2026, 12, 15), 1), date(2027, 1, 15))
        self.assertEqual(add_months(date(2026, 1, 31), -1), date(2025, 12, 31))
        self.assertEqual(add_months(date(2026, 1, 15), -13), date(2024, 12, 15))

    def test_add_months_accepts_datetime(self) -> None:
        self.assertEqual(add_months(datetime(2026, 1, 31, 23, 0, tzinfo=UTC), 1), date(2026, 2, 28))

    def test_add_months_rejects_invalid_months(self) -> None:
        for months in (True, 1.5, "1"):
            with self.subTest(months=months):
                with self.assertRaises(SubscriptionValidationError):
                    add_months(date(2026, 1, 1), months)  # type: ignore[arg-type]

    def test_add_months_rejects_year_out_of_range(self) -> None:
        with self.assertRaises(SubscriptionValidationError):
            add_months(date(1, 1, 1), -1)
        with self.assertRaises(SubscriptionValidationError):
            add_months(date(9999, 12, 1), 1)

    def test_add_months_rejects_non_date(self) -> None:
        with self.assertRaises(SubscriptionValidationError):
            add_months("2026-01-01", 1)  # type: ignore[arg-type]

    def test_advance_period_by_interval(self) -> None:
        self.assertEqual(advance_period(date(2026, 1, 1), "monthly"), date(2026, 2, 1))
        self.assertEqual(advance_period(date(2026, 1, 1), BillingInterval.QUARTERLY), date(2026, 4, 1))
        self.assertEqual(advance_period(date(2026, 1, 1), "yearly"), date(2027, 1, 1))

    def test_coerce_interval(self) -> None:
        self.assertIs(coerce_interval("monthly"), BillingInterval.MONTHLY)
        self.assertEqual(BillingInterval.MONTHLY.months, 1)
        self.assertEqual(BillingInterval.QUARTERLY.months, 3)
        self.assertEqual(BillingInterval.YEARLY.months, 12)
        for value in ("weekly", 1, None):
            with self.subTest(value=value):
                with self.assertRaises(SubscriptionValidationError):
                    coerce_interval(value)  # type: ignore[arg-type]


class ProrateAmountTests(unittest.TestCase):
    def test_prorate_full_zero_and_half(self) -> None:
        amount = Money("30.00", "USD")
        self.assertEqual(prorate_amount(amount, 30, 30), amount)
        self.assertEqual(prorate_amount(amount, 0, 30), Money.zero("USD"))
        self.assertEqual(prorate_amount(amount, 15, 30), Money("15.00", "USD"))

    def test_prorate_fractional_rounding(self) -> None:
        amount = Money("10.00", "USD")
        self.assertEqual(prorate_amount(amount, 1, 3), Money("3.33", "USD"))
        self.assertEqual(prorate_amount(amount, 1, 3, rounding=ROUND_DOWN), Money("3.33", "USD"))
        self.assertEqual(prorate_amount(amount, 2, 3), Money("6.67", "USD"))
        self.assertEqual(prorate_amount(amount, 2, 3, rounding=ROUND_UP), Money("6.67", "USD"))

    def test_prorate_zero_decimal_currency(self) -> None:
        self.assertEqual(prorate_amount(Money("100", "JPY"), 1, 3), Money("33", "JPY"))

    def test_prorate_validation(self) -> None:
        amount = Money("10.00", "USD")
        with self.assertRaises(SubscriptionValidationError):
            prorate_amount(amount, -1, 10)
        with self.assertRaises(SubscriptionValidationError):
            prorate_amount(amount, 11, 10)
        with self.assertRaises(SubscriptionValidationError):
            prorate_amount(amount, 1, 0)
        with self.assertRaises(SubscriptionValidationError):
            prorate_amount(amount, True, 10)  # type: ignore[arg-type]
        with self.assertRaises(SubscriptionValidationError):
            prorate_amount(amount, 1, 1.5)  # type: ignore[arg-type]
        with self.assertRaises(BillingValidationError):
            prorate_amount("10", 1, 10)  # type: ignore[arg-type]
        with self.assertRaises(InvalidRoundingModeError):
            prorate_amount(amount, 1, 10, rounding="BAD")


class SubscriptionValidationTests(unittest.TestCase):
    def test_create_monthly_quarterly_yearly_periods(self) -> None:
        monthly = Subscription.create("s1", "acct", plan(), date(2026, 1, 15))
        self.assertEqual(monthly.period_end, date(2026, 2, 15))
        self.assertEqual(monthly.interval, BillingInterval.MONTHLY)
        self.assertIsNone(monthly.trial_end)
        quarterly = Subscription.create("s2", "acct", plan(), date(2026, 1, 15), interval="quarterly")
        self.assertEqual(quarterly.period_end, date(2026, 4, 15))
        yearly = Subscription.create("s3", "acct", plan(), date(2026, 1, 15), interval="yearly")
        self.assertEqual(yearly.period_end, date(2027, 1, 15))

    def test_create_clamps_month_end_period(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 31))
        self.assertEqual(sub.period_end, date(2026, 2, 28))
        self.assertEqual(sub.period_days, 28)

    def test_create_with_trial_days(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 1), trial_days=14)
        self.assertEqual(sub.trial_end, date(2026, 1, 15))
        self.assertEqual(sub.trial_days, 14)
        self.assertEqual(sub.billing_start, date(2026, 1, 15))

    def test_create_zero_trial_days(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 1), trial_days=0)
        self.assertIsNone(sub.trial_end)
        self.assertEqual(sub.trial_days, 0)
        self.assertEqual(sub.billing_start, date(2026, 1, 1))

    def test_create_validation(self) -> None:
        with self.assertRaises(SubscriptionValidationError):
            Subscription.create("s1", "acct", plan(), date(2026, 1, 1), trial_days=-1)
        with self.assertRaises(SubscriptionValidationError):
            Subscription.create("s1", "acct", plan(), date(2026, 1, 1), trial_days=True)  # type: ignore[arg-type]
        with self.assertRaises(SubscriptionValidationError):
            Subscription.create("s1", "acct", "plan", date(2026, 1, 1))  # type: ignore[arg-type]
        with self.assertRaises(BillingValidationError):
            Subscription.create("bad id", "acct", plan(), date(2026, 1, 1))
        with self.assertRaises(BillingValidationError):
            Subscription.create("s1", "bad id", plan(), date(2026, 1, 1))
        with self.assertRaises(SubscriptionValidationError):
            Subscription.create("s1", "acct", plan(), date(2026, 1, 1), interval="weekly")

    def test_direct_constructor_validation(self) -> None:
        with self.assertRaises(SubscriptionValidationError):
            Subscription("s1", "acct", plan(), date(2026, 1, 2), date(2026, 1, 1))
        with self.assertRaises(SubscriptionValidationError):
            Subscription("s1", "acct", plan(), date(2026, 1, 1), date(2026, 2, 1), trial_end=date(2026, 1, 1))
        with self.assertRaises(SubscriptionValidationError):
            Subscription("s1", "acct", "plan", date(2026, 1, 1), date(2026, 2, 1))  # type: ignore[arg-type]
        with self.assertRaises(SubscriptionValidationError):
            Subscription("s1", "acct", plan(), "2026-01-01", date(2026, 2, 1))  # type: ignore[arg-type]

    def test_period_and_trial_properties(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 1), trial_days=10)
        self.assertEqual(sub.period_days, 31)
        self.assertEqual(sub.trial_days, 10)
        self.assertEqual(sub.billing_start, date(2026, 1, 11))
        self.assertEqual(sub.period_start, date(2026, 1, 1))
        self.assertEqual(sub.period_end, date(2026, 2, 1))

    def test_contains_half_open_period(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 1))
        self.assertFalse(sub.contains(date(2025, 12, 31)))
        self.assertTrue(sub.contains(date(2026, 1, 1)))
        self.assertTrue(sub.contains(date(2026, 1, 31)))
        self.assertFalse(sub.contains(date(2026, 2, 1)))

    def test_is_trialing_boundaries(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 1), trial_days=14)
        self.assertFalse(sub.is_trialing(date(2025, 12, 31)))
        self.assertTrue(sub.is_trialing(date(2026, 1, 1)))
        self.assertTrue(sub.is_trialing(date(2026, 1, 14)))
        self.assertFalse(sub.is_trialing(date(2026, 1, 15)))
        self.assertFalse(sub.is_trialing(date(2026, 2, 1)))

    def test_is_trialing_without_trial(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 1))
        self.assertFalse(sub.is_trialing(date(2026, 1, 1)))
        self.assertEqual(sub.trial_remaining_days(date(2026, 1, 1)), 0)

    def test_trial_remaining_days(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 1), trial_days=14)
        self.assertEqual(sub.trial_remaining_days(date(2026, 1, 1)), 14)
        self.assertEqual(sub.trial_remaining_days(date(2026, 1, 10)), 5)
        self.assertEqual(sub.trial_remaining_days(date(2026, 1, 15)), 0)

    def test_is_trialing_accepts_datetime_and_defaults_now(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2000, 1, 1), trial_days=1)
        self.assertFalse(sub.is_trialing())
        today = datetime.now(UTC).date()
        active = Subscription.create("s2", "acct", plan(), today - timedelta(days=1), trial_days=30)
        self.assertTrue(active.is_trialing())
        self.assertTrue(active.is_trialing(datetime.now(UTC)))

    def test_next_period_and_renew(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 15), interval="monthly")
        nxt = sub.next_period()
        self.assertEqual(nxt.period_start, date(2026, 2, 15))
        self.assertEqual(nxt.period_end, date(2026, 3, 15))
        self.assertEqual(nxt.plan, sub.plan)
        self.assertEqual(nxt.interval, BillingInterval.MONTHLY)
        self.assertEqual(sub.period_start, date(2026, 1, 15))
        self.assertEqual(sub.renew().period_start, nxt.period_start)

    def test_next_period_after_month_end(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 31))
        nxt = sub.next_period()
        self.assertEqual(nxt.period_start, date(2026, 2, 28))
        self.assertEqual(nxt.period_end, date(2026, 3, 28))


class SubscriptionProrationTests(unittest.TestCase):
    def test_upgrade_mid_period(self) -> None:
        sub = Subscription.create("s1", "acct", plan(fixed_fee="29.00"), date(2026, 1, 1))
        result = sub.prorate_change(plan("ent", fixed_fee="100.00"), as_of=date(2026, 1, 16))
        self.assertIsInstance(result, ProrationResult)
        self.assertEqual(result.total_days, 31)
        self.assertEqual(result.remaining_days, 16)
        self.assertEqual(result.old_plan_credit, Money("14.97", "USD"))
        self.assertEqual(result.new_plan_charge, Money("51.61", "USD"))
        self.assertEqual(result.net_amount, Money("36.64", "USD"))
        self.assertEqual(result.amount_due, Money("36.64", "USD"))
        self.assertEqual(result.credit_due, Money("0.00", "USD"))
        self.assertTrue(result.is_upgrade)
        self.assertFalse(result.is_downgrade)
        self.assertFalse(result.is_trial)

    def test_downgrade_mid_period_returns_credit(self) -> None:
        sub = Subscription.create("s1", "acct", plan(fixed_fee="100.00"), date(2026, 1, 1))
        result = sub.prorate_change(plan("pro", fixed_fee="29.00"), as_of=date(2026, 1, 16))
        self.assertEqual(result.old_plan_credit, Money("51.61", "USD"))
        self.assertEqual(result.new_plan_charge, Money("14.97", "USD"))
        self.assertEqual(result.net_amount, Money("-36.64", "USD"))
        self.assertEqual(result.credit_due, Money("36.64", "USD"))
        self.assertEqual(result.amount_due, Money("0.00", "USD"))
        self.assertTrue(result.is_downgrade)
        self.assertFalse(result.is_upgrade)

    def test_same_price_change_has_zero_net(self) -> None:
        sub = Subscription.create("s1", "acct", plan(fixed_fee="29.00"), date(2026, 1, 1))
        result = sub.prorate_change(plan("pro2", fixed_fee="29.00"), as_of=date(2026, 1, 16))
        self.assertEqual(result.net_amount, Money.zero("USD"))
        self.assertFalse(result.is_upgrade)
        self.assertFalse(result.is_downgrade)

    def test_proration_at_period_start_charges_full_period(self) -> None:
        sub = Subscription.create("s1", "acct", plan(fixed_fee="29.00"), date(2026, 1, 1))
        result = sub.prorate_change(plan("ent", fixed_fee="100.00"), as_of=date(2026, 1, 1))
        self.assertEqual(result.remaining_days, 31)
        self.assertEqual(result.old_plan_credit, Money("29.00", "USD"))
        self.assertEqual(result.new_plan_charge, Money("100.00", "USD"))
        self.assertEqual(result.net_amount, Money("71.00", "USD"))

    def test_proration_at_period_end_is_zero(self) -> None:
        sub = Subscription.create("s1", "acct", plan(fixed_fee="29.00"), date(2026, 1, 1))
        result = sub.prorate_change(plan("ent", fixed_fee="100.00"), as_of=date(2026, 2, 1))
        self.assertEqual(result.remaining_days, 0)
        self.assertEqual(result.net_amount, Money.zero("USD"))

    def test_proration_rounding_modes(self) -> None:
        sub = Subscription.create("s1", "acct", plan(fixed_fee="10.00"), date(2026, 1, 1))
        new_plan = plan("ent", fixed_fee="10.00")
        half_up = sub.prorate_change(new_plan, as_of=date(2026, 1, 16), rounding=ROUND_HALF_UP)
        down = sub.prorate_change(new_plan, as_of=date(2026, 1, 16), rounding=ROUND_DOWN)
        self.assertEqual(half_up.new_plan_charge, Money("5.16", "USD"))
        self.assertEqual(down.new_plan_charge, Money("5.16", "USD"))
        self.assertEqual(half_up.rounding, ROUND_HALF_UP)
        self.assertEqual(down.rounding, ROUND_DOWN)

    def test_proration_rounding_effect_with_fraction(self) -> None:
        sub = Subscription.create("s1", "acct", plan(fixed_fee="10.00"), date(2026, 1, 1))
        new_plan = plan("ent", fixed_fee="10.00")
        result = sub.prorate_change(new_plan, as_of=date(2026, 1, 16), rounding=ROUND_UP)
        self.assertEqual(result.new_plan_charge, Money("5.17", "USD"))

    def test_proration_outside_period_rejected(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 1))
        for as_of in (date(2025, 12, 31), date(2026, 2, 2)):
            with self.subTest(as_of=as_of):
                with self.assertRaises(ProrationError):
                    sub.prorate_change(plan("ent"), as_of=as_of)

    def test_proration_currency_mismatch(self) -> None:
        sub = Subscription.create("s1", "acct", plan(currency="USD"), date(2026, 1, 1))
        with self.assertRaises(CurrencyMismatchError):
            sub.prorate_change(plan("ent", currency="EUR"), as_of=date(2026, 1, 16))

    def test_proration_invalid_plan_and_rounding(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 1))
        with self.assertRaises(ProrationError):
            sub.prorate_change("plan", as_of=date(2026, 1, 16))  # type: ignore[arg-type]
        with self.assertRaises(InvalidRoundingModeError):
            sub.prorate_change(plan("ent"), as_of=date(2026, 1, 16), rounding="BAD")

    def test_proration_during_trial(self) -> None:
        sub = Subscription.create(
            "s1", "acct", plan(fixed_fee="29.00"), date(2026, 1, 1), trial_days=14
        )
        result = sub.prorate_change(plan("ent", fixed_fee="100.00"), as_of=date(2026, 1, 10))
        self.assertTrue(result.is_trial)
        self.assertEqual(result.remaining_days, 17)
        self.assertEqual(result.old_plan_credit, Money.zero("USD"))
        self.assertEqual(result.new_plan_charge, Money("54.84", "USD"))
        self.assertEqual(result.net_amount, Money("54.84", "USD"))

    def test_proration_at_trial_end_is_not_trial(self) -> None:
        sub = Subscription.create(
            "s1", "acct", plan(fixed_fee="29.00"), date(2026, 1, 1), trial_days=14
        )
        result = sub.prorate_change(plan("ent", fixed_fee="100.00"), as_of=date(2026, 1, 15))
        self.assertFalse(result.is_trial)
        self.assertEqual(result.remaining_days, 17)
        self.assertEqual(result.old_plan_credit, Money("15.90", "USD"))
        self.assertEqual(result.new_plan_charge, Money("54.84", "USD"))
        self.assertEqual(result.net_amount, Money("38.94", "USD"))

    def test_proration_when_trial_covers_whole_period(self) -> None:
        sub = Subscription.create(
            "s1", "acct", plan(fixed_fee="29.00"), date(2026, 1, 1), trial_days=45
        )
        result = sub.prorate_change(plan("ent", fixed_fee="100.00"), as_of=date(2026, 1, 10))
        self.assertTrue(result.is_trial)
        self.assertEqual(result.remaining_days, 0)
        self.assertEqual(result.old_plan_credit, Money.zero("USD"))
        self.assertEqual(result.new_plan_charge, Money.zero("USD"))
        self.assertEqual(result.net_amount, Money.zero("USD"))

    def test_proration_with_quarterly_period(self) -> None:
        sub = Subscription.create(
            "s1", "acct", plan(fixed_fee="90.00"), date(2026, 1, 1), interval="quarterly"
        )
        result = sub.prorate_change(plan("ent", fixed_fee="180.00"), as_of=date(2026, 2, 15))
        self.assertEqual(result.total_days, 90)
        self.assertEqual(result.remaining_days, 45)
        self.assertEqual(result.old_plan_credit, Money("45.00", "USD"))
        self.assertEqual(result.new_plan_charge, Money("90.00", "USD"))
        self.assertEqual(result.net_amount, Money("45.00", "USD"))

    def test_proration_with_yearly_period(self) -> None:
        sub = Subscription.create(
            "s1", "acct", plan(fixed_fee="365.00"), date(2026, 1, 1), interval="yearly"
        )
        result = sub.prorate_change(plan("ent", fixed_fee="730.00"), as_of=date(2026, 7, 2))
        self.assertEqual(result.total_days, 365)
        self.assertEqual(result.remaining_days, 183)
        self.assertEqual(result.old_plan_credit, Money("183.00", "USD"))
        self.assertEqual(result.new_plan_charge, Money("366.00", "USD"))

    def test_change_plan_returns_updated_subscription(self) -> None:
        sub = Subscription.create("s1", "acct", plan(fixed_fee="29.00"), date(2026, 1, 1))
        new_plan = plan("ent", fixed_fee="100.00")
        updated, result = sub.change_plan(new_plan, as_of=date(2026, 1, 16))
        self.assertEqual(updated.plan, new_plan)
        self.assertEqual(updated.period_start, sub.period_start)
        self.assertEqual(updated.period_end, sub.period_end)
        self.assertEqual(sub.plan.plan_id, "pro")
        self.assertEqual(result.old_plan.plan_id, "pro")
        self.assertEqual(result.new_plan.plan_id, "ent")

    def test_change_plan_validation_propagates(self) -> None:
        sub = Subscription.create("s1", "acct", plan(), date(2026, 1, 1))
        with self.assertRaises(ProrationError):
            sub.change_plan(plan("ent"), as_of=date(2026, 3, 1))

    def test_proration_result_validation(self) -> None:
        old = plan("pro", fixed_fee="29.00")
        new = plan("ent", fixed_fee="100.00")
        base = {
            "subscription_id": "s1",
            "account_id": "acct",
            "as_of": date(2026, 1, 16),
            "old_plan": old,
            "new_plan": new,
            "period_start": date(2026, 1, 1),
            "period_end": date(2026, 2, 1),
            "total_days": 31,
            "remaining_days": 16,
            "old_plan_credit": Money("14.97", "USD"),
            "new_plan_charge": Money("51.61", "USD"),
            "net_amount": Money("36.64", "USD"),
            "is_upgrade": True,
            "is_downgrade": False,
            "is_trial": False,
        }
        self.assertEqual(ProrationResult(**base).net_amount, Money("36.64", "USD"))
        bad_net = dict(base, net_amount=Money("1.00", "USD"))
        with self.assertRaises(ProrationError):
            ProrationResult(**bad_net)
        bad_days = dict(base, total_days=0)
        with self.assertRaises(ProrationError):
            ProrationResult(**bad_days)
        bad_flags = dict(base, is_upgrade="yes")
        with self.assertRaises(ProrationError):
            ProrationResult(**bad_flags)
        bad_currency = dict(base, old_plan_credit=Money("14.97", "EUR"))
        with self.assertRaises(CurrencyMismatchError):
            ProrationResult(**bad_currency)
        bad_rounding = dict(base, rounding="BAD")
        with self.assertRaises(InvalidRoundingModeError):
            ProrationResult(**bad_rounding)

    def test_proration_result_rejects_invalid_plans(self) -> None:
        old = plan()
        with self.assertRaises(ProrationError):
            ProrationResult(
                subscription_id="s1", account_id="acct", as_of=date(2026, 1, 16),
                old_plan="plan", new_plan=old, period_start=date(2026, 1, 1),
                period_end=date(2026, 2, 1), total_days=31, remaining_days=16,
                old_plan_credit=Money("1.00", "USD"), new_plan_charge=Money("1.00", "USD"),
                net_amount=Money.zero("USD"), is_upgrade=False, is_downgrade=False,
                is_trial=False,
            )  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
