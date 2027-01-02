"""Tests for FlowForge billing usage rating, discounts, coupons, and tax order."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal

from flowforge.billing import (
    AppliedDiscount,
    BillingValidationError,
    Coupon,
    CouponError,
    CurrencyMismatchError,
    DiscountKind,
    FixedDiscount,
    InvalidDiscountError,
    LineItem,
    LineKind,
    MetricCharge,
    Money,
    PercentageDiscount,
    PricingPlan,
    PricingTier,
    RatingEngine,
    RatingError,
    RatingResult,
    Tax,
    UsageAggregate,
    UsageRecord,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_plan() -> PricingPlan:
    return PricingPlan.tiered(
        "pro",
        "Pro",
        (
            PricingTier("100", "0.10"),
            PricingTier("500", "0.08"),
            PricingTier(None, "0.05"),
        ),
        fixed_fee="29.00",
    )


def make_records() -> tuple[UsageRecord, ...]:
    return (
        UsageRecord("r1", "acct-1", "requests", Decimal("60"), T0),
        UsageRecord("r2", "acct-1", "requests", Decimal("50"), T0 + timedelta(seconds=1)),
        UsageRecord("r3", "acct-1", "storage", Decimal("10"), T0 + timedelta(seconds=2)),
    )


class UsageRecordTests(unittest.TestCase):
    def test_usage_record_valid_and_normalizes_naive_datetime(self) -> None:
        record = UsageRecord("r1", "acct", "requests", "2.5", datetime(2026, 1, 1, 1, 2, 3))
        self.assertEqual(record.quantity, Decimal("2.5"))
        self.assertEqual(record.occurred_at.tzinfo, UTC)
        self.assertIsNone(record.unit)

    def test_usage_record_accepts_unit(self) -> None:
        record = UsageRecord("r1", "acct", "storage", 1, T0, unit="GB-hours")
        self.assertEqual(record.unit, "GB-hours")

    def test_usage_record_rejects_invalid_ids(self) -> None:
        for kwargs in (
            {"record_id": ""},
            {"record_id": "bad id"},
            {"account_id": ""},
            {"account_id": "bad id"},
            {"metric": ""},
            {"metric": "bad metric"},
        ):
            payload = {
                "record_id": "r1",
                "account_id": "acct",
                "metric": "requests",
                "quantity": Decimal("1"),
                "occurred_at": T0,
            }
            payload.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(BillingValidationError):
                    UsageRecord(**payload)  # type: ignore[arg-type]

    def test_usage_record_rejects_negative_and_float_quantity(self) -> None:
        with self.assertRaises(BillingValidationError):
            UsageRecord("r1", "acct", "requests", Decimal("-1"), T0)
        with self.assertRaises(BillingValidationError):
            UsageRecord("r1", "acct", "requests", 1.5, T0)  # type: ignore[arg-type]

    def test_usage_record_rejects_invalid_unit(self) -> None:
        for unit in ("", "   ", "x" * 33, 123):
            with self.subTest(unit=unit):
                with self.assertRaises(BillingValidationError):
                    UsageRecord("r1", "acct", "requests", 1, T0, unit=unit)  # type: ignore[arg-type]

    def test_usage_record_rejects_non_datetime(self) -> None:
        with self.assertRaises(BillingValidationError):
            UsageRecord("r1", "acct", "requests", 1, "2026-01-01")  # type: ignore[arg-type]


class AggregationTests(unittest.TestCase):
    def test_aggregate_empty(self) -> None:
        self.assertEqual(RatingEngine().aggregate(()), ())

    def test_aggregate_single_metric_sums_quantity_and_counts(self) -> None:
        aggregates = RatingEngine().aggregate(make_records()[:2])
        self.assertEqual(len(aggregates), 1)
        self.assertEqual(aggregates[0], UsageAggregate("requests", Decimal("110"), 2))

    def test_aggregate_sorts_metrics(self) -> None:
        aggregates = RatingEngine().aggregate(make_records())
        self.assertEqual([item.metric for item in aggregates], ["requests", "storage"])
        self.assertEqual(aggregates[0].quantity, Decimal("110"))
        self.assertEqual(aggregates[1].quantity, Decimal("10"))

    def test_aggregate_preserves_zero_quantity_metrics(self) -> None:
        record = UsageRecord("r1", "acct", "requests", Decimal("0"), T0)
        aggregates = RatingEngine().aggregate((record,))
        self.assertEqual(aggregates[0].quantity, Decimal("0"))
        self.assertEqual(aggregates[0].record_count, 1)

    def test_aggregate_rejects_non_usage_record(self) -> None:
        with self.assertRaises(RatingError):
            RatingEngine().aggregate(("not-a-record",))  # type: ignore[arg-type]


class RatingEngineTests(unittest.TestCase):
    def test_rate_fixed_and_usage_lines(self) -> None:
        result = RatingEngine().rate(make_plan(), make_records())
        self.assertIsInstance(result, RatingResult)
        self.assertEqual(result.account_id, "acct-1")
        self.assertEqual(result.plan_id, "pro")
        self.assertEqual(result.subtotal, Money("40.80", "USD"))
        self.assertEqual(result.total, Money("40.80", "USD"))
        self.assertEqual(result.record_count, 3)
        self.assertEqual(len(result.charge_lines), 3)
        self.assertEqual(result.lines[0].kind, LineKind.FIXED)
        self.assertEqual(result.lines[0].amount, Money("29.00", "USD"))
        self.assertEqual(result.lines[1].metric, "requests")
        self.assertEqual(result.lines[1].quantity, Decimal("110"))
        self.assertEqual(result.lines[1].amount, Money("10.80", "USD"))
        self.assertEqual(result.lines[1].record_ids, ("r1", "r2"))
        self.assertEqual(result.lines[2].metric, "storage")
        self.assertEqual(result.lines[2].amount, Money("1.00", "USD"))

    def test_rate_metrics_summary(self) -> None:
        result = RatingEngine().rate(make_plan(), make_records())
        self.assertEqual(len(result.metrics), 2)
        self.assertIsInstance(result.metrics[0], MetricCharge)
        self.assertEqual(result.metrics[0].metric, "requests")
        self.assertEqual(result.metrics[0].record_count, 2)
        self.assertEqual(result.metrics[0].charge, Money("10.80", "USD"))
        self.assertEqual(result.metrics[1].charge, Money("1.00", "USD"))

    def test_rate_omits_zero_fixed_fee_line(self) -> None:
        plan = PricingPlan.per_unit("basic", "Basic", "0.10")
        records = (UsageRecord("r1", "acct", "requests", Decimal("5"), T0),)
        result = RatingEngine().rate(plan, records)
        self.assertEqual(len(result.lines), 1)
        self.assertEqual(result.lines[0].kind, LineKind.USAGE)
        self.assertEqual(result.lines[0].amount, Money("0.50", "USD"))

    def test_rate_with_no_records_returns_fixed_fee_only(self) -> None:
        result = RatingEngine().rate(make_plan(), ())
        self.assertIsNone(result.account_id)
        self.assertEqual(result.subtotal, Money("29.00", "USD"))
        self.assertEqual(result.record_count, 0)
        self.assertEqual(result.metrics, ())

    def test_rate_with_no_records_and_zero_fixed_fee(self) -> None:
        plan = PricingPlan.per_unit("free", "Free", "0")
        result = RatingEngine().rate(plan, ())
        self.assertEqual(result.lines, ())
        self.assertEqual(result.total, Money.zero("USD"))

    def test_rate_applies_free_allowance_per_metric(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "1.00", included_quantity="10")
        records = (
            UsageRecord("r1", "acct", "a", Decimal("15"), T0),
            UsageRecord("r2", "acct", "b", Decimal("5"), T0),
        )
        result = RatingEngine().rate(plan, records)
        self.assertEqual(result.lines[0].amount, Money("5.00", "USD"))
        self.assertEqual(result.lines[1].amount, Money("0.00", "USD"))

    def test_rate_explicit_matching_account_id(self) -> None:
        result = RatingEngine().rate(make_plan(), make_records(), account_id="acct-1")
        self.assertEqual(result.account_id, "acct-1")

    def test_rate_account_id_mismatch_raises(self) -> None:
        with self.assertRaises(RatingError):
            RatingEngine().rate(make_plan(), make_records(), account_id="other")

    def test_rate_mixed_account_records_raise(self) -> None:
        records = (
            UsageRecord("r1", "acct-1", "requests", 1, T0),
            UsageRecord("r2", "acct-2", "requests", 1, T0),
        )
        with self.assertRaises(RatingError):
            RatingEngine().rate(make_plan(), records)

    def test_rate_rejects_invalid_plan_and_records(self) -> None:
        with self.assertRaises(RatingError):
            RatingEngine().rate("plan", ())  # type: ignore[arg-type]
        with self.assertRaises(RatingError):
            RatingEngine().rate(make_plan(), ("record",))  # type: ignore[arg-type]

    def test_rate_invalid_account_id(self) -> None:
        with self.assertRaises(BillingValidationError):
            RatingEngine().rate(make_plan(), (), account_id="bad id")

    def test_rate_aggregated_mapping(self) -> None:
        result = RatingEngine().rate_aggregated(
            make_plan(), {"storage": "10", "requests": Decimal("110")}, account_id="acct"
        )
        self.assertEqual(result.account_id, "acct")
        self.assertEqual(result.record_count, 0)
        self.assertEqual(result.subtotal, Money("40.80", "USD"))
        self.assertEqual([line.metric for line in result.lines if line.kind is LineKind.USAGE], ["requests", "storage"])

    def test_rate_aggregated_empty_mapping(self) -> None:
        result = RatingEngine().rate_aggregated(make_plan(), {})
        self.assertEqual(result.subtotal, Money("29.00", "USD"))
        self.assertEqual(result.metrics, ())

    def test_rate_aggregated_validation(self) -> None:
        with self.assertRaises(RatingError):
            RatingEngine().rate_aggregated(make_plan(), [])  # type: ignore[arg-type]
        with self.assertRaises(RatingError):
            RatingEngine().rate_aggregated("plan", {})  # type: ignore[arg-type]
        with self.assertRaises(BillingValidationError):
            RatingEngine().rate_aggregated(make_plan(), {"requests": "-1"})
        with self.assertRaises(BillingValidationError):
            RatingEngine().rate_aggregated(make_plan(), {"bad metric": "1"})
        with self.assertRaises(BillingValidationError):
            RatingEngine().rate_aggregated(make_plan(), {"requests": 1.5})  # type: ignore[dict-item]

    def test_engine_rounding_default_and_override(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "0.005")
        records = (UsageRecord("r1", "acct", "requests", Decimal("1"), T0),)
        default_result = RatingEngine().rate(plan, records)
        self.assertEqual(default_result.subtotal, Money("0.00", "USD"))
        override_result = RatingEngine().rate(plan, records, rounding=ROUND_UP)
        self.assertEqual(override_result.subtotal, Money("0.01", "USD"))
        engine = RatingEngine(rounding=ROUND_UP)
        self.assertEqual(engine.rounding, ROUND_UP)
        self.assertEqual(engine.rate(plan, records).subtotal, Money("0.01", "USD"))

    def test_rate_rejects_invalid_engine_rounding(self) -> None:
        from flowforge.billing import InvalidRoundingModeError
        with self.assertRaises(InvalidRoundingModeError):
            RatingEngine(rounding="BAD")
        with self.assertRaises(InvalidRoundingModeError):
            RatingEngine().rate(make_plan(), (), rounding="BAD")

    def test_rate_rejects_non_boolean_tax_inclusive(self) -> None:
        with self.assertRaises(BillingValidationError):
            RatingEngine().rate(make_plan(), (), tax_inclusive="yes")  # type: ignore[arg-type]


class DiscountTests(unittest.TestCase):
    def test_percentage_discount_basic_and_rounding(self) -> None:
        discount = PercentageDiscount("10")
        self.assertEqual(discount.discount_for(Money("39.00", "USD")), Money("3.90", "USD"))
        self.assertEqual(
            PercentageDiscount("33.333").discount_for(Money("1.00", "USD")),
            Money("0.33", "USD"),
        )
        self.assertEqual(
            PercentageDiscount("33.333").discount_for(Money("1.00", "USD"), rounding=ROUND_UP),
            Money("0.34", "USD"),
        )

    def test_percentage_discount_max_cap(self) -> None:
        discount = PercentageDiscount("50", max_amount=Money("10.00", "USD"))
        self.assertEqual(discount.discount_for(Money("100.00", "USD")), Money("10.00", "USD"))
        self.assertEqual(discount.discount_for(Money("10.00", "USD")), Money("5.00", "USD"))

    def test_percentage_discount_cap_currency_mismatch(self) -> None:
        discount = PercentageDiscount("10", max_amount=Money("10.00", "EUR"))
        with self.assertRaises(CurrencyMismatchError):
            discount.discount_for(Money("100.00", "USD"))

    def test_percentage_discount_validation(self) -> None:
        for percent in ("-1", "100.01", 5.5):
            with self.subTest(percent=percent):
                with self.assertRaises((InvalidDiscountError, BillingValidationError)):
                    PercentageDiscount(percent)  # type: ignore[arg-type]
        with self.assertRaises(InvalidDiscountError):
            PercentageDiscount("10", label="")
        with self.assertRaises(InvalidDiscountError):
            PercentageDiscount("10", max_amount=Money("-1.00", "USD"))

    def test_percentage_discount_rejects_invalid_subtotal(self) -> None:
        with self.assertRaises(BillingValidationError):
            PercentageDiscount("10").discount_for(Money("-1.00", "USD"))
        with self.assertRaises(BillingValidationError):
            PercentageDiscount("10").discount_for("10")  # type: ignore[arg-type]

    def test_fixed_discount_basic_and_clamp(self) -> None:
        discount = FixedDiscount(Money("5.00", "USD"))
        self.assertEqual(discount.discount_for(Money("20.00", "USD")), Money("5.00", "USD"))
        self.assertEqual(discount.discount_for(Money("3.00", "USD")), Money("3.00", "USD"))

    def test_fixed_discount_currency_mismatch(self) -> None:
        with self.assertRaises(CurrencyMismatchError):
            FixedDiscount(Money("5.00", "EUR")).discount_for(Money("20.00", "USD"))

    def test_fixed_discount_validation(self) -> None:
        with self.assertRaises(InvalidDiscountError):
            FixedDiscount(Money("-1.00", "USD"))
        with self.assertRaises(InvalidDiscountError):
            FixedDiscount("5")  # type: ignore[arg-type]
        with self.assertRaises(InvalidDiscountError):
            FixedDiscount(Money("5.00", "USD"), label=" ")

    def test_fixed_discount_rejects_invalid_subtotal(self) -> None:
        with self.assertRaises(BillingValidationError):
            FixedDiscount(Money("5.00", "USD")).discount_for(Money("-1.00", "USD"))
        with self.assertRaises(BillingValidationError):
            FixedDiscount(Money("5.00", "USD")).discount_for("5")  # type: ignore[arg-type]

    def test_discount_sequence_percentage_then_fixed(self) -> None:
        result = RatingEngine().rate(
            make_plan(),
            (UsageRecord("r1", "acct", "requests", Decimal("100"), T0),),
            discounts=(PercentageDiscount("10", label="Ten off"), FixedDiscount(Money("5.00", "USD"))),
        )
        self.assertEqual(result.subtotal, Money("39.00", "USD"))
        self.assertEqual(result.discounts[0].kind, DiscountKind.PERCENTAGE)
        self.assertEqual(result.discounts[0].amount, Money("3.90", "USD"))
        self.assertEqual(result.discounts[0].percent, Decimal("10"))
        self.assertEqual(result.discounts[1].kind, DiscountKind.FIXED)
        self.assertEqual(result.discounts[1].amount, Money("5.00", "USD"))
        self.assertEqual(result.discount_total, Money("8.90", "USD"))
        self.assertEqual(result.discounted_subtotal, Money("30.10", "USD"))
        self.assertEqual(result.discount_lines[0].amount, Money("-3.90", "USD"))

    def test_fixed_discount_cannot_make_subtotal_negative(self) -> None:
        result = RatingEngine().rate(
            make_plan(),
            (UsageRecord("r1", "acct", "requests", Decimal("100"), T0),),
            discounts=(FixedDiscount(Money("100.00", "USD")), PercentageDiscount("10")),
        )
        self.assertEqual(result.discount_total, Money("39.00", "USD"))
        self.assertEqual(result.discounted_subtotal, Money("0.00", "USD"))
        self.assertEqual(result.discounts[1].amount, Money("0.00", "USD"))
        self.assertEqual(result.total, Money("0.00", "USD"))

    def test_invalid_discount_type_rejected(self) -> None:
        with self.assertRaises(InvalidDiscountError):
            RatingEngine().rate(make_plan(), (), discounts=("bad",))  # type: ignore[arg-type]

    def test_discount_currency_mismatch_raises(self) -> None:
        with self.assertRaises(CurrencyMismatchError):
            RatingEngine().rate(
                make_plan(),
                (UsageRecord("r1", "acct", "requests", 1, T0),),
                discounts=(FixedDiscount(Money("1.00", "EUR")),),
            )


class CouponTests(unittest.TestCase):
    def test_coupon_validation_and_defaults(self) -> None:
        coupon = Coupon("SAVE10", PercentageDiscount("10"))
        self.assertTrue(coupon.active)
        self.assertEqual(coupon.used_count, 0)
        self.assertIsNone(coupon.max_uses)
        self.assertIsNone(coupon.expires_at)

    def test_coupon_rejects_invalid_fields(self) -> None:
        bad_values = (
            {"code": "bad code"},
            {"discount": "10%"},
            {"max_uses": 0},
            {"max_uses": True},
            {"used_count": -1},
            {"used_count": 3, "max_uses": 2},
            {"active": "yes"},
            {"min_subtotal": Money("-1.00", "USD")},
        )
        for kwargs in bad_values:
            payload = {"code": "SAVE", "discount": PercentageDiscount("10")}
            payload.update(kwargs)
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((InvalidDiscountError, BillingValidationError)):
                    Coupon(**payload)  # type: ignore[arg-type]

    def test_coupon_normalizes_expiry(self) -> None:
        coupon = Coupon("SAVE", PercentageDiscount("10"), expires_at=datetime(2026, 2, 1))
        self.assertEqual(coupon.expires_at.tzinfo, UTC)

    def test_coupon_is_expired_boundary(self) -> None:
        coupon = Coupon("SAVE", PercentageDiscount("10"), expires_at=T0)
        self.assertTrue(coupon.is_expired(now=T0))
        self.assertTrue(coupon.is_expired(now=T0 + timedelta(seconds=1)))
        self.assertFalse(coupon.is_expired(now=T0 - timedelta(seconds=1)))

    def test_coupon_is_available(self) -> None:
        coupon = Coupon("SAVE", PercentageDiscount("10"), max_uses=2, used_count=1)
        self.assertTrue(coupon.is_available(now=T0))
        exhausted = Coupon("SAVE", PercentageDiscount("10"), max_uses=2, used_count=2)
        self.assertFalse(exhausted.is_available(now=T0))
        inactive = Coupon("SAVE", PercentageDiscount("10"), active=False)
        self.assertFalse(inactive.is_available(now=T0))

    def test_coupon_validate_for_inactive_expired_exhausted(self) -> None:
        subtotal = Money("100.00", "USD")
        with self.assertRaises(CouponError) as inactive:
            Coupon("SAVE", PercentageDiscount("10"), active=False).validate_for(subtotal, now=T0)
        self.assertEqual(inactive.exception.reason, "inactive")
        with self.assertRaises(CouponError) as expired:
            Coupon("SAVE", PercentageDiscount("10"), expires_at=T0).validate_for(subtotal, now=T0)
        self.assertEqual(expired.exception.reason, "expired")
        with self.assertRaises(CouponError) as exhausted:
            Coupon("SAVE", PercentageDiscount("10"), max_uses=1, used_count=1).validate_for(subtotal, now=T0)
        self.assertEqual(exhausted.exception.reason, "usage_limit_reached")

    def test_coupon_min_subtotal_validation(self) -> None:
        coupon = Coupon("SAVE", PercentageDiscount("10"), min_subtotal=Money("50.00", "USD"))
        with self.assertRaises(CouponError) as captured:
            coupon.validate_for(Money("49.99", "USD"), now=T0)
        self.assertEqual(captured.exception.reason, "minimum_subtotal_not_met")
        coupon.validate_for(Money("50.00", "USD"), now=T0)

    def test_coupon_min_subtotal_currency_mismatch(self) -> None:
        coupon = Coupon("SAVE", PercentageDiscount("10"), min_subtotal=Money("50.00", "EUR"))
        with self.assertRaises(CurrencyMismatchError):
            coupon.validate_for(Money("100.00", "USD"), now=T0)

    def test_coupon_discount_for_and_redeem(self) -> None:
        coupon = Coupon("SAVE", PercentageDiscount("20"), max_uses=2)
        amount = coupon.discount_for(Money("100.00", "USD"), now=T0)
        self.assertEqual(amount, Money("20.00", "USD"))
        redeemed, redeemed_amount = coupon.redeem(Money("100.00", "USD"), now=T0)
        self.assertEqual(redeemed_amount, Money("20.00", "USD"))
        self.assertEqual(redeemed.used_count, 1)
        self.assertEqual(coupon.used_count, 0)

    def test_coupon_fixed_discount_currency_mismatch(self) -> None:
        coupon = Coupon("SAVE5", FixedDiscount(Money("5.00", "EUR")))
        with self.assertRaises(CurrencyMismatchError):
            coupon.discount_for(Money("100.00", "USD"), now=T0)

    def test_coupon_applied_after_discounts(self) -> None:
        result = RatingEngine().rate(
            make_plan(),
            (UsageRecord("r1", "acct", "requests", Decimal("100"), T0),),
            discounts=(PercentageDiscount("10"),),
            coupon=Coupon("SAVE", PercentageDiscount("20")),
            now=T0,
        )
        self.assertEqual(result.subtotal, Money("39.00", "USD"))
        self.assertEqual(result.discounts[0].amount, Money("3.90", "USD"))
        self.assertEqual(result.discounts[1].kind, DiscountKind.COUPON)
        self.assertEqual(result.discounts[1].code, "SAVE")
        self.assertEqual(result.discounts[1].amount, Money("7.02", "USD"))
        self.assertEqual(result.discounted_subtotal, Money("28.08", "USD"))

    def test_coupon_min_subtotal_checked_against_original_subtotal(self) -> None:
        coupon = Coupon("SAVE", PercentageDiscount("20"), min_subtotal=Money("35.00", "USD"))
        result = RatingEngine().rate(
            make_plan(),
            (UsageRecord("r1", "acct", "requests", Decimal("100"), T0),),
            discounts=(FixedDiscount(Money("10.00", "USD")),),
            coupon=coupon,
            now=T0,
        )
        self.assertEqual(result.discounts[1].amount, Money("5.80", "USD"))

    def test_coupon_expired_in_rating(self) -> None:
        coupon = Coupon("OLD", PercentageDiscount("10"), expires_at=T0)
        with self.assertRaises(CouponError):
            RatingEngine().rate(make_plan(), (), coupon=coupon, now=T0)

    def test_coupon_inactive_in_rating(self) -> None:
        coupon = Coupon("OFF", PercentageDiscount("10"), active=False)
        with self.assertRaises(CouponError):
            RatingEngine().rate(make_plan(), (), coupon=coupon, now=T0)

    def test_coupon_exhausted_in_rating(self) -> None:
        coupon = Coupon("USED", PercentageDiscount("10"), max_uses=1, used_count=1)
        with self.assertRaises(CouponError):
            RatingEngine().rate(make_plan(), (), coupon=coupon, now=T0)

    def test_coupon_wrong_type_in_rating(self) -> None:
        with self.assertRaises(InvalidDiscountError):
            RatingEngine().rate(make_plan(), (), coupon="SAVE")  # type: ignore[arg-type]

    def test_coupon_fixed_discount_applied_in_rating(self) -> None:
        result = RatingEngine().rate(
            make_plan(),
            (UsageRecord("r1", "acct", "requests", Decimal("100"), T0),),
            coupon=Coupon("FIVE", FixedDiscount(Money("5.00", "USD"))),
            now=T0,
        )
        self.assertEqual(result.discount_total, Money("5.00", "USD"))
        self.assertIsNone(result.discounts[0].percent)


class RatingTaxOrderTests(unittest.TestCase):
    def test_tax_is_applied_after_discounts(self) -> None:
        result = RatingEngine().rate(
            make_plan(),
            (UsageRecord("r1", "acct", "requests", Decimal("100"), T0),),
            discounts=(PercentageDiscount("10"), FixedDiscount(Money("5.00", "USD"))),
            coupon=Coupon("SAVE", PercentageDiscount("20")),
            tax=Tax("8.25", "Sales"),
            now=T0,
        )
        self.assertEqual(result.subtotal, Money("39.00", "USD"))
        self.assertEqual(result.discount_total, Money("14.92", "USD"))
        self.assertEqual(result.discounted_subtotal, Money("24.08", "USD"))
        self.assertEqual(result.tax_total, Money("1.99", "USD"))
        self.assertEqual(result.total, Money("26.07", "USD"))
        self.assertEqual(result.tax_breakdown.net, Money("24.08", "USD"))
        self.assertEqual(result.net_total, Money("24.08", "USD"))

    def test_tax_without_discounts(self) -> None:
        result = RatingEngine().rate(
            make_plan(),
            (UsageRecord("r1", "acct", "requests", Decimal("100"), T0),),
            tax=Tax("10", "VAT"),
        )
        self.assertEqual(result.subtotal, Money("39.00", "USD"))
        self.assertEqual(result.tax_total, Money("3.90", "USD"))
        self.assertEqual(result.total, Money("42.90", "USD"))

    def test_tax_inclusive_rating(self) -> None:
        result = RatingEngine().rate(
            make_plan(),
            (UsageRecord("r1", "acct", "requests", Decimal("100"), T0),),
            tax=Tax("10", "VAT"),
            tax_inclusive=True,
        )
        self.assertEqual(result.discounted_subtotal, Money("39.00", "USD"))
        self.assertEqual(result.tax_total, Money("3.55", "USD"))
        self.assertEqual(result.total, Money("39.00", "USD"))
        self.assertEqual(result.tax_breakdown.net, Money("35.45", "USD"))
        self.assertEqual(result.net_total, Money("35.45", "USD"))
        self.assertTrue(result.tax_breakdown.inclusive)

    def test_tax_zero_amount(self) -> None:
        plan = PricingPlan.per_unit("free", "Free", "0")
        result = RatingEngine().rate(plan, (), tax=Tax("10"))
        self.assertEqual(result.tax_total, Money.zero("USD"))
        self.assertEqual(result.total, Money.zero("USD"))

    def test_invalid_tax_object_raises(self) -> None:
        with self.assertRaises(BillingValidationError):
            RatingEngine().rate(make_plan(), (), tax="10")  # type: ignore[arg-type]


class LineItemTests(unittest.TestCase):
    def test_line_item_rejects_invalid_signs_and_types(self) -> None:
        with self.assertRaises(BillingValidationError):
            LineItem("bad", Money("1.00", "USD"), LineKind.DISCOUNT)
        with self.assertRaises(BillingValidationError):
            LineItem("bad", Money("-1.00", "USD"), LineKind.USAGE)
        with self.assertRaises(BillingValidationError):
            LineItem("", Money("1.00", "USD"), LineKind.USAGE)
        with self.assertRaises(BillingValidationError):
            LineItem("bad", "1", LineKind.USAGE)  # type: ignore[arg-type]

    def test_line_item_coerces_kind_and_validates_quantity(self) -> None:
        line = LineItem("Usage", Money("1.00", "USD"), "usage")  # type: ignore[arg-type]
        self.assertEqual(line.kind, LineKind.USAGE)
        with self.assertRaises(BillingValidationError):
            LineItem("Usage", Money("1.00", "USD"), LineKind.USAGE, quantity="-1")
        with self.assertRaises(BillingValidationError):
            LineItem("Usage", Money("1.00", "USD"), LineKind.USAGE, unit_price="-1")

    def test_applied_discount_defaults(self) -> None:
        applied = AppliedDiscount(
            kind=DiscountKind.FIXED,
            label="Fixed",
            amount=Money("1.00", "USD"),
        )
        self.assertIsNone(applied.percent)
        self.assertIsNone(applied.code)


if __name__ == "__main__":
    unittest.main()
