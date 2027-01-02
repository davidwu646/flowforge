"""Tests for FlowForge billing pricing plans and tier boundaries."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal

from flowforge.billing import (
    BillingValidationError,
    Currency,
    Money,
    PlanCharge,
    PricingModel,
    PricingPlan,
    PricingPlanError,
    PricingTier,
    TierCharge,
)


def tiered_plan() -> PricingPlan:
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


class PricingTierTests(unittest.TestCase):
    def test_tier_accepts_decimal_int_and_string_values(self) -> None:
        tier = PricingTier(100, "0.1", 1)
        self.assertEqual(tier.up_to, Decimal("100"))
        self.assertEqual(tier.unit_price, Decimal("0.1"))
        self.assertEqual(tier.flat_fee, Decimal("1"))

    def test_tier_is_immutable(self) -> None:
        tier = PricingTier("100", "0.10")
        with self.assertRaises(FrozenInstanceError):
            tier.unit_price = Decimal("0.20")  # type: ignore[misc]

    def test_tier_rejects_non_positive_boundary(self) -> None:
        for boundary in ("0", "-1", "-0.01"):
            with self.subTest(boundary=boundary):
                with self.assertRaises(PricingPlanError):
                    PricingTier(boundary, "0.10")

    def test_tier_rejects_negative_prices_and_fees(self) -> None:
        for args in (("100", "-0.01"), ("100", "0.10", "-1")):
            with self.subTest(args=args):
                with self.assertRaises(PricingPlanError):
                    PricingTier(*args)

    def test_tier_rejects_float_inputs(self) -> None:
        with self.assertRaises(BillingValidationError):
            PricingTier("100", 0.1)  # type: ignore[arg-type]
        with self.assertRaises(BillingValidationError):
            PricingTier(100.0, "0.1")  # type: ignore[arg-type]

    def test_tier_unbounded_property(self) -> None:
        self.assertTrue(PricingTier(None, "0.05").is_unbounded)
        self.assertFalse(PricingTier("100", "0.10").is_unbounded)


class PricingPlanValidationTests(unittest.TestCase):
    def test_per_unit_plan_construction_and_defaults(self) -> None:
        plan = PricingPlan.per_unit("basic", "Basic", "0.02")
        self.assertEqual(plan.pricing_model, PricingModel.PER_UNIT)
        self.assertEqual(plan.currency, Currency("USD", 2, "$"))
        self.assertEqual(plan.fixed_fee, Decimal("0"))
        self.assertEqual(plan.included_quantity, Decimal("0"))
        self.assertEqual(plan.unit_price, Decimal("0.02"))
        self.assertEqual(plan.tiers, ())

    def test_tiered_plan_construction(self) -> None:
        plan = tiered_plan()
        self.assertEqual(plan.pricing_model, PricingModel.TIERED)
        self.assertEqual(len(plan.tiers), 3)
        self.assertIsNone(plan.unit_price)

    def test_plan_rejects_invalid_plan_id(self) -> None:
        for plan_id in ("", "bad id", "x" * 129):
            with self.subTest(plan_id=plan_id):
                with self.assertRaises(BillingValidationError):
                    PricingPlan.per_unit(plan_id, "Basic", "0.02")

    def test_plan_rejects_empty_or_long_name(self) -> None:
        for name in ("", "   ", "x" * 201):
            with self.subTest(name=name):
                with self.assertRaises(PricingPlanError):
                    PricingPlan.per_unit("basic", name, "0.02")

    def test_plan_rejects_unsupported_pricing_model(self) -> None:
        with self.assertRaises(PricingPlanError):
            PricingPlan("p", "P", pricing_model="volume", unit_price="1")  # type: ignore[arg-type]
        with self.assertRaises(PricingPlanError):
            PricingPlan("p", "P", pricing_model=1, unit_price="1")  # type: ignore[arg-type]

    def test_per_unit_requires_unit_price(self) -> None:
        with self.assertRaises(PricingPlanError):
            PricingPlan.per_unit("p", "P", None)  # type: ignore[arg-type]

    def test_per_unit_rejects_tiers(self) -> None:
        with self.assertRaises(PricingPlanError):
            PricingPlan(
                "p",
                "P",
                pricing_model=PricingModel.PER_UNIT,
                unit_price="1",
                tiers=(PricingTier(None, "1"),),
            )

    def test_tiered_requires_tiers_and_rejects_unit_price(self) -> None:
        with self.assertRaises(PricingPlanError):
            PricingPlan.tiered("p", "P", ())
        with self.assertRaises(PricingPlanError):
            PricingPlan(
                "p",
                "P",
                pricing_model=PricingModel.TIERED,
                unit_price="1",
                tiers=(PricingTier(None, "1"),),
            )

    def test_tiered_rejects_non_tier_values(self) -> None:
        with self.assertRaises(PricingPlanError):
            PricingPlan.tiered("p", "P", (("100", "1"),))  # type: ignore[arg-type]

    def test_tiered_requires_unbounded_final_tier(self) -> None:
        with self.assertRaises(PricingPlanError):
            PricingPlan.tiered("p", "P", (PricingTier("100", "0.1"),))
        with self.assertRaises(PricingPlanError):
            PricingPlan.tiered("p", "P", (PricingTier("100", "0.1"), PricingTier("200", "0.05")))

    def test_tiered_only_final_tier_may_be_unbounded(self) -> None:
        with self.assertRaises(PricingPlanError):
            PricingPlan.tiered(
                "p",
                "P",
                (PricingTier(None, "0.1"), PricingTier("100", "0.05"), PricingTier(None, "0.02")),
            )

    def test_tiered_requires_strictly_increasing_boundaries(self) -> None:
        for tiers in (
            (PricingTier("100", "0.1"), PricingTier("100", "0.05"), PricingTier(None, "0.02")),
            (PricingTier("200", "0.1"), PricingTier("100", "0.05"), PricingTier(None, "0.02")),
        ):
            with self.subTest(tiers=tiers):
                with self.assertRaises(PricingPlanError):
                    PricingPlan.tiered("p", "P", tiers)

    def test_plan_rejects_negative_fixed_fee_and_included_quantity(self) -> None:
        with self.assertRaises(PricingPlanError):
            PricingPlan.per_unit("p", "P", "1", fixed_fee="-1")
        with self.assertRaises(PricingPlanError):
            PricingPlan.per_unit("p", "P", "1", included_quantity="-1")

    def test_plan_rejects_float_values(self) -> None:
        with self.assertRaises(BillingValidationError):
            PricingPlan.per_unit("p", "P", 0.01)  # type: ignore[arg-type]
        with self.assertRaises(BillingValidationError):
            PricingPlan.per_unit("p", "P", "0.01", fixed_fee=1.5)  # type: ignore[arg-type]

    def test_plan_rejects_unknown_currency(self) -> None:
        from flowforge.billing import UnsupportedCurrencyError
        with self.assertRaises(UnsupportedCurrencyError):
            PricingPlan.per_unit("p", "P", "1", currency="ZZZ")

    def test_recurring_charge_is_money(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "1", fixed_fee="12.34", currency="EUR")
        self.assertEqual(plan.recurring_charge, Money("12.34", "EUR"))

    def test_plan_currency_is_normalized(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "1", currency="eur")
        self.assertEqual(plan.currency.code, "EUR")


class PricingPlanCalculationTests(unittest.TestCase):
    def test_chargeable_quantity_subtracts_free_allowance(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "1", included_quantity="10")
        self.assertEqual(plan.chargeable_quantity("0"), Decimal("0"))
        self.assertEqual(plan.chargeable_quantity("10"), Decimal("0"))
        self.assertEqual(plan.chargeable_quantity("15.5"), Decimal("5.5"))

    def test_chargeable_quantity_rejects_negative(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "1")
        with self.assertRaises(PricingPlanError):
            plan.chargeable_quantity("-1")
        with self.assertRaises(BillingValidationError):
            plan.chargeable_quantity(1.5)  # type: ignore[arg-type]

    def test_per_unit_calculation_with_fixed_fee_and_allowance(self) -> None:
        plan = PricingPlan.per_unit(
            "p", "P", "0.05", fixed_fee="10.00", included_quantity="100"
        )
        charge = plan.calculate("250")
        self.assertIsInstance(charge, PlanCharge)
        self.assertEqual(charge.chargeable_quantity, Decimal("150"))
        self.assertEqual(charge.fixed_fee, Money("10.00", "USD"))
        self.assertEqual(charge.usage_charge, Money("7.50", "USD"))
        self.assertEqual(charge.total, Money("17.50", "USD"))

    def test_per_unit_tier_charge_details(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "0.05")
        charge = plan.calculate("20")
        self.assertEqual(len(charge.tier_charges), 1)
        detail = charge.tier_charges[0]
        self.assertIsInstance(detail, TierCharge)
        self.assertEqual(detail.quantity, Decimal("20"))
        self.assertEqual(detail.unit_amount, Money("1.00", "USD"))
        self.assertEqual(detail.flat_fee, Money("0.00", "USD"))
        self.assertEqual(detail.amount, Money("1.00", "USD"))

    def test_zero_quantity_charges_only_fixed_fee(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "0.05", fixed_fee="9.99")
        charge = plan.calculate("0")
        self.assertEqual(charge.usage_charge, Money("0.00", "USD"))
        self.assertEqual(charge.total, Money("9.99", "USD"))
        self.assertEqual(charge.tier_charges[0].amount, Money("0.00", "USD"))

    def test_tiered_exact_first_boundary(self) -> None:
        charge = tiered_plan().calculate("100")
        self.assertEqual([t.quantity for t in charge.tier_charges], [Decimal("100"), Decimal("0"), Decimal("0")])
        self.assertEqual(charge.usage_charge, Money("10.00", "USD"))
        self.assertEqual(charge.total, Money("39.00", "USD"))

    def test_tiered_just_over_first_boundary(self) -> None:
        charge = tiered_plan().calculate("100.01")
        self.assertEqual([t.quantity for t in charge.tier_charges], [Decimal("100"), Decimal("0.01"), Decimal("0")])
        self.assertEqual(charge.usage_charge, Money("10.00", "USD"))
        self.assertEqual(charge.total, Money("39.00", "USD"))

    def test_tiered_exact_second_boundary(self) -> None:
        charge = tiered_plan().calculate("500")
        self.assertEqual([t.quantity for t in charge.tier_charges], [Decimal("100"), Decimal("400"), Decimal("0")])
        self.assertEqual(charge.usage_charge, Money("42.00", "USD"))
        self.assertEqual(charge.total, Money("71.00", "USD"))

    def test_tiered_above_second_boundary(self) -> None:
        charge = tiered_plan().calculate("600")
        self.assertEqual([t.quantity for t in charge.tier_charges], [Decimal("100"), Decimal("400"), Decimal("100")])
        self.assertEqual(charge.usage_charge, Money("47.00", "USD"))
        self.assertEqual(charge.total, Money("76.00", "USD"))

    def test_tiered_allocates_all_tiers_for_large_quantity(self) -> None:
        charge = tiered_plan().calculate("1000")
        self.assertEqual([t.quantity for t in charge.tier_charges], [Decimal("100"), Decimal("400"), Decimal("500")])
        self.assertEqual(charge.usage_charge, Money("67.00", "USD"))

    def test_tiered_allocation_returns_zero_slices_for_unused_tiers(self) -> None:
        allocation = tiered_plan().tier_allocation("10")
        self.assertEqual([qty for _, qty in allocation], [Decimal("10"), Decimal("0"), Decimal("0")])

    def test_included_quantity_shifts_tier_boundaries(self) -> None:
        plan = PricingPlan.tiered(
            "p",
            "P",
            (PricingTier("100", "1"), PricingTier(None, "0.5")),
            included_quantity="100",
        )
        charge = plan.calculate("250")
        self.assertEqual(charge.chargeable_quantity, Decimal("150"))
        self.assertEqual([t.quantity for t in charge.tier_charges], [Decimal("100"), Decimal("50")])
        self.assertEqual(charge.usage_charge, Money("125.00", "USD"))

    def test_included_quantity_can_cover_all_usage(self) -> None:
        plan = PricingPlan.tiered(
            "p",
            "P",
            (PricingTier("100", "1"), PricingTier(None, "0.5")),
            included_quantity="1000",
        )
        charge = plan.calculate("500")
        self.assertEqual(charge.chargeable_quantity, Decimal("0"))
        self.assertEqual(charge.usage_charge, Money("0.00", "USD"))
        self.assertEqual(charge.total, Money("0.00", "USD"))

    def test_tier_flat_fee_applies_only_when_tier_used(self) -> None:
        plan = PricingPlan.tiered(
            "p",
            "P",
            (
                PricingTier("100", "0.10", flat_fee="5.00"),
                PricingTier(None, "0.05", flat_fee="10.00"),
            ),
        )
        first = plan.calculate("100")
        self.assertEqual(first.usage_charge, Money("15.00", "USD"))
        second = plan.calculate("150")
        self.assertEqual(second.tier_charges[0].amount, Money("15.00", "USD"))
        self.assertEqual(second.tier_charges[1].amount, Money("12.50", "USD"))
        self.assertEqual(second.usage_charge, Money("27.50", "USD"))

    def test_tiered_fractional_quantity_and_rounding(self) -> None:
        plan = PricingPlan.tiered(
            "p",
            "P",
            (PricingTier("100", "0.001"), PricingTier(None, "0.0005")),
        )
        self.assertEqual(plan.usage_charge("150"), Money("0.12", "USD"))
        self.assertEqual(plan.usage_charge("150", rounding=ROUND_UP), Money("0.13", "USD"))
        self.assertEqual(plan.usage_charge("150.5", rounding=ROUND_HALF_UP), Money("0.13", "USD"))

    def test_tiered_rounds_each_tier_amount(self) -> None:
        plan = PricingPlan.tiered(
            "p",
            "P",
            (PricingTier("1", "0.005"), PricingTier(None, "0.005")),
        )
        charge = plan.calculate("2", rounding=ROUND_HALF_UP)
        self.assertEqual(charge.tier_charges[0].amount, Money("0.01", "USD"))
        self.assertEqual(charge.tier_charges[1].amount, Money("0.01", "USD"))
        self.assertEqual(charge.usage_charge, Money("0.02", "USD"))

    def test_rounding_mode_down_for_usage(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "0.001")
        self.assertEqual(plan.usage_charge("9", rounding=ROUND_DOWN), Money("0.00", "USD"))
        self.assertEqual(plan.usage_charge("9", rounding=ROUND_UP), Money("0.01", "USD"))

    def test_plan_calculation_rejects_negative_and_float_quantity(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "1")
        with self.assertRaises(PricingPlanError):
            plan.calculate("-1")
        with self.assertRaises(BillingValidationError):
            plan.calculate(1.5)  # type: ignore[arg-type]

    def test_plan_calculation_rejects_invalid_rounding(self) -> None:
        from flowforge.billing import InvalidRoundingModeError
        with self.assertRaises(InvalidRoundingModeError):
            PricingPlan.per_unit("p", "P", "1").calculate("1", rounding="BAD")

    def test_usage_charge_and_total_charge_helpers(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "2", fixed_fee="5")
        self.assertEqual(plan.usage_charge("3"), Money("6.00", "USD"))
        self.assertEqual(plan.total_charge("3"), Money("11.00", "USD"))

    def test_plan_charge_fields_are_consistent(self) -> None:
        plan = tiered_plan()
        charge = plan.calculate("250")
        self.assertEqual(charge.plan_id, "pro")
        self.assertEqual(charge.currency.code, "USD")
        self.assertEqual(charge.quantity, Decimal("250"))
        self.assertEqual(charge.included_quantity, Decimal("0"))
        self.assertEqual(charge.fixed_fee + charge.usage_charge, charge.total)
        self.assertEqual(sum((t.amount for t in charge.tier_charges), Money.zero("USD")), charge.usage_charge)

    def test_non_usd_currency_plan(self) -> None:
        plan = PricingPlan.per_unit("p", "P", "0.10", currency="JPY", fixed_fee="100")
        charge = plan.calculate("15")
        self.assertEqual(charge.fixed_fee, Money("100", "JPY"))
        self.assertEqual(charge.usage_charge, Money("2", "JPY"))
        self.assertEqual(charge.total, Money("102", "JPY"))


if __name__ == "__main__":
    unittest.main()
