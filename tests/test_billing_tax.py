"""Tests for FlowForge billing tax rates, conversions, and regional tables."""

from __future__ import annotations

import unittest
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal

from flowforge.billing import (
    BillingValidationError,
    CurrencyMismatchError,
    InvalidTaxRateError,
    Money,
    Tax,
    TaxBreakdown,
    TaxError,
    TaxRegionNotFoundError,
    TaxTable,
)


class TaxRateTests(unittest.TestCase):
    def test_tax_accepts_decimal_int_and_string_rates(self) -> None:
        self.assertEqual(Tax(Decimal("8.25")).rate, Decimal("8.25"))
        self.assertEqual(Tax(10).rate, Decimal("10"))
        self.assertEqual(Tax(" 7.5 ").rate, Decimal("7.5"))

    def test_tax_accepts_boundary_rates(self) -> None:
        self.assertEqual(Tax(0).tax_on(Money("100", "USD")), Money.zero("USD"))
        self.assertEqual(Tax(100).tax_on(Money("100", "USD")), Money("100.00", "USD"))

    def test_tax_rejects_out_of_range_rates(self) -> None:
        for rate in ("-0.01", "100.01", 101):
            with self.subTest(rate=rate):
                with self.assertRaises(InvalidTaxRateError) as captured:
                    Tax(rate)
                self.assertIsInstance(captured.exception, TaxError)
                self.assertIsInstance(captured.exception, BillingValidationError)

    def test_tax_rejects_float_rate(self) -> None:
        with self.assertRaises(BillingValidationError):
            Tax(8.25)  # type: ignore[arg-type]

    def test_tax_rejects_bool_and_non_finite_rate(self) -> None:
        for rate in (True, Decimal("NaN"), Decimal("Infinity"), "bad"):
            with self.subTest(rate=rate):
                with self.assertRaises(BillingValidationError):
                    Tax(rate)  # type: ignore[arg-type]

    def test_tax_rejects_invalid_name(self) -> None:
        for name in ("", "   ", "x" * 101, 123):
            with self.subTest(name=name):
                with self.assertRaises(BillingValidationError):
                    Tax("5", name=name)  # type: ignore[arg-type]

    def test_tax_rejects_non_boolean_inclusive(self) -> None:
        with self.assertRaises(BillingValidationError):
            Tax("5", inclusive="yes")  # type: ignore[arg-type]

    def test_tax_fraction_property(self) -> None:
        self.assertEqual(Tax("8.25").fraction, Decimal("0.0825"))
        self.assertEqual(Tax(0).fraction, Decimal("0"))

    def test_tax_tax_on_basic_and_zero(self) -> None:
        tax = Tax("8.25", "Sales tax")
        self.assertEqual(tax.tax_on(Money("100.00", "USD")), Money("8.25", "USD"))
        self.assertEqual(tax.tax_on(Money("0.00", "USD")), Money("0.00", "USD"))

    def test_tax_tax_on_rounding_modes(self) -> None:
        tax = Tax("8.25")
        amount = Money("10.01", "USD")
        self.assertEqual(tax.tax_on(amount), Money("0.83", "USD"))
        self.assertEqual(tax.tax_on(amount, rounding=ROUND_UP), Money("0.83", "USD"))
        self.assertEqual(Tax("10").tax_on(Money("0.05", "USD"), rounding=ROUND_DOWN), Money("0.00", "USD"))
        self.assertEqual(Tax("10").tax_on(Money("0.05", "USD"), rounding=ROUND_HALF_UP), Money("0.01", "USD"))

    def test_tax_tax_on_respects_currency_precision(self) -> None:
        self.assertEqual(Tax("8.25").tax_on(Money("100", "JPY")), Money("8", "JPY"))
        self.assertEqual(Tax("8.25").tax_on(Money("100", "KWD")), Money("8.250", "KWD"))

    def test_tax_gross_from_net(self) -> None:
        tax = Tax("10")
        self.assertEqual(tax.gross_from_net(Money("100.00", "USD")), Money("110.00", "USD"))

    def test_tax_net_from_gross(self) -> None:
        tax = Tax("10")
        self.assertEqual(tax.net_from_gross(Money("110.00", "USD")), Money("100.00", "USD"))

    def test_tax_net_from_gross_rounding(self) -> None:
        tax = Tax("10")
        gross = Money("100.00", "USD")
        self.assertEqual(tax.net_from_gross(gross), Money("90.91", "USD"))
        self.assertEqual(tax.net_from_gross(gross, rounding=ROUND_DOWN), Money("90.90", "USD"))

    def test_tax_tax_within(self) -> None:
        tax = Tax("10")
        self.assertEqual(tax.tax_within(Money("110.00", "USD")), Money("10.00", "USD"))
        self.assertEqual(tax.tax_within(Money("100.00", "USD")), Money("9.09", "USD"))

    def test_tax_add_breakdown_invariants(self) -> None:
        breakdown = Tax("8.25", "Sales").add(Money("100.00", "USD"))
        self.assertIsInstance(breakdown, TaxBreakdown)
        self.assertEqual(breakdown.net, Money("100.00", "USD"))
        self.assertEqual(breakdown.tax, Money("8.25", "USD"))
        self.assertEqual(breakdown.gross, Money("108.25", "USD"))
        self.assertFalse(breakdown.inclusive)
        self.assertEqual(breakdown.name, "Sales")
        self.assertEqual(breakdown.rate, Decimal("8.25"))
        self.assertEqual(breakdown.currency.code, "USD")
        self.assertEqual(breakdown.net + breakdown.tax, breakdown.gross)

    def test_tax_extract_breakdown_invariants(self) -> None:
        breakdown = Tax("10", "VAT").extract(Money("110.00", "USD"))
        self.assertEqual(breakdown.net, Money("100.00", "USD"))
        self.assertEqual(breakdown.tax, Money("10.00", "USD"))
        self.assertEqual(breakdown.gross, Money("110.00", "USD"))
        self.assertTrue(breakdown.inclusive)

    def test_tax_extract_rounding_keeps_net_plus_tax_equal_gross(self) -> None:
        breakdown = Tax("10").extract(Money("100.00", "USD"))
        self.assertEqual(breakdown.net, Money("90.91", "USD"))
        self.assertEqual(breakdown.tax, Money("9.09", "USD"))
        self.assertEqual(breakdown.net + breakdown.tax, breakdown.gross)

    def test_tax_apply_uses_configured_inclusive_mode(self) -> None:
        inclusive = Tax("10", inclusive=True)
        self.assertTrue(inclusive.apply(Money("110.00", "USD")).inclusive)
        self.assertEqual(inclusive.apply(Money("110.00", "USD")).tax, Money("10.00", "USD"))
        exclusive = Tax("10", inclusive=False)
        self.assertFalse(exclusive.apply(Money("100.00", "USD")).inclusive)

    def test_tax_apply_explicit_inclusive_override(self) -> None:
        tax = Tax("10", inclusive=False)
        self.assertEqual(tax.apply(Money("110.00", "USD"), inclusive=True).tax, Money("10.00", "USD"))
        self.assertEqual(tax.apply(Money("100.00", "USD"), inclusive=False).tax, Money("10.00", "USD"))

    def test_tax_apply_rejects_non_boolean_inclusive(self) -> None:
        with self.assertRaises(BillingValidationError):
            Tax("10").apply(Money("1.00", "USD"), inclusive="yes")  # type: ignore[arg-type]

    def test_tax_convert_between_inclusive_and_exclusive(self) -> None:
        tax = Tax("10")
        self.assertEqual(
            tax.convert(Money("100.00", "USD"), from_inclusive=False, to_inclusive=True),
            Money("110.00", "USD"),
        )
        self.assertEqual(
            tax.convert(Money("110.00", "USD"), from_inclusive=True, to_inclusive=False),
            Money("100.00", "USD"),
        )

    def test_tax_convert_same_mode_is_identity(self) -> None:
        tax = Tax("10")
        amount = Money("100.00", "USD")
        self.assertEqual(
            tax.convert(amount, from_inclusive=False, to_inclusive=False), amount
        )
        self.assertEqual(
            tax.convert(amount, from_inclusive=True, to_inclusive=True), amount
        )

    def test_tax_convert_rejects_non_booleans(self) -> None:
        with self.assertRaises(BillingValidationError):
            Tax("10").convert(Money("1", "USD"), from_inclusive=1, to_inclusive=False)  # type: ignore[arg-type]

    def test_tax_rejects_negative_amount(self) -> None:
        tax = Tax("10")
        for method in (tax.tax_on, tax.gross_from_net, tax.net_from_gross, tax.tax_within, tax.add, tax.extract):
            with self.subTest(method=method):
                with self.assertRaises(BillingValidationError):
                    method(Money("-1.00", "USD"))

    def test_tax_rejects_non_money(self) -> None:
        with self.assertRaises(BillingValidationError):
            Tax("10").tax_on("100.00")  # type: ignore[arg-type]

    def test_tax_zero_rate_inclusive_and_exclusive(self) -> None:
        tax = Tax("0")
        self.assertEqual(tax.add(Money("10.00", "USD")).tax, Money.zero("USD"))
        self.assertEqual(tax.extract(Money("10.00", "USD")).net, Money("10.00", "USD"))


class TaxBreakdownTests(unittest.TestCase):
    def test_breakdown_to_dict(self) -> None:
        breakdown = Tax("10", "VAT").add(Money("100.00", "USD"))
        payload = breakdown.to_dict()
        self.assertEqual(payload["name"], "VAT")
        self.assertEqual(payload["rate"], "10")
        self.assertEqual(payload["net"]["amount"], "100.00")
        self.assertEqual(payload["tax"]["amount"], "10.00")
        self.assertEqual(payload["gross"]["amount"], "110.00")

    def test_breakdown_rejects_currency_mismatch(self) -> None:
        with self.assertRaises(CurrencyMismatchError):
            TaxBreakdown(
                net=Money("100.00", "USD"),
                tax=Money("10.00", "EUR"),
                gross=Money("110.00", "USD"),
                rate=Decimal("10"),
                name="Tax",
                inclusive=False,
            )

    def test_breakdown_rejects_inconsistent_totals(self) -> None:
        with self.assertRaises(BillingValidationError):
            TaxBreakdown(
                net=Money("100.00", "USD"),
                tax=Money("10.00", "USD"),
                gross=Money("111.00", "USD"),
                rate=Decimal("10"),
                name="Tax",
                inclusive=False,
            )

    def test_breakdown_rejects_negative_amounts(self) -> None:
        with self.assertRaises(BillingValidationError):
            TaxBreakdown(
                net=Money("-1.00", "USD"),
                tax=Money("0.00", "USD"),
                gross=Money("-1.00", "USD"),
                rate=Decimal("0"),
                name="Tax",
                inclusive=False,
            )

    def test_breakdown_rejects_non_money(self) -> None:
        with self.assertRaises(BillingValidationError):
            TaxBreakdown(
                net="100",  # type: ignore[arg-type]
                tax=Money("0.00", "USD"),
                gross=Money("100.00", "USD"),
                rate=Decimal("0"),
                name="Tax",
                inclusive=False,
            )


class TaxTableTests(unittest.TestCase):
    def test_table_from_mapping_and_exact_resolution(self) -> None:
        table = TaxTable.from_mapping({"US": "5", "US-CA": Decimal("8.25")})
        self.assertEqual(table.resolve("US").rate, Decimal("5"))
        self.assertEqual(table.resolve("US-CA").rate, Decimal("8.25"))
        self.assertEqual(table.tax_for("US-CA").name, "US-CA")

    def test_table_normalizes_region_codes(self) -> None:
        table = TaxTable({"us_ca": "8.25"})
        self.assertEqual(table.resolve(" us-ca ").rate, Decimal("8.25"))
        self.assertEqual(table.regions, ("US-CA",))

    def test_table_parent_region_fallback(self) -> None:
        table = TaxTable({"US": "5", "US-CA": "8.25"})
        self.assertEqual(table.resolve("US-NY").rate, Decimal("5"))
        self.assertEqual(table.resolve("US-CA").rate, Decimal("8.25"))

    def test_table_default_fallback(self) -> None:
        default = Tax("20", "Default")
        table = TaxTable({"US": "5"}, default=default)
        self.assertIs(table.default, default)
        self.assertIs(table.resolve("FR"), default)
        self.assertIs(table.resolve("US-NY"), table.resolve("US"))

    def test_table_unknown_region_raises(self) -> None:
        table = TaxTable({"US": "5"})
        with self.assertRaises(TaxRegionNotFoundError) as captured:
            table.resolve("FR")
        self.assertEqual(captured.exception.region, "FR")
        self.assertEqual(captured.exception.details["region"], "FR")

    def test_table_register_accepts_tax_object_and_rate(self) -> None:
        table = TaxTable()
        tax = Tax("7.5", "State")
        self.assertIs(table.register("US-CA", tax), tax)
        registered = table.register("DE", "19", name="VAT", inclusive=True)
        self.assertEqual(registered.name, "VAT")
        self.assertTrue(registered.inclusive)
        self.assertEqual(table.resolve("DE").rate, Decimal("19"))

    def test_table_register_replaces_existing_region(self) -> None:
        table = TaxTable({"US": "5"})
        table.register("US", "7")
        self.assertEqual(table.resolve("US").rate, Decimal("7"))
        self.assertEqual(table.regions, ("US",))

    def test_table_regions_are_sorted(self) -> None:
        table = TaxTable({"US": "5", "CA": "13", "DE": "19"})
        self.assertEqual(table.regions, ("CA", "DE", "US"))

    def test_table_contains(self) -> None:
        table = TaxTable({"US": "5"}, default=Tax("10"))
        self.assertIn("US", table)
        self.assertIn("US-NY", table)
        self.assertIn("FR", table)
        self.assertNotIn("bad region", table)

    def test_table_without_default_does_not_contain_unknown(self) -> None:
        table = TaxTable({"US": "5"})
        self.assertNotIn("FR", table)
        self.assertIn("US-NY", table)

    def test_table_apply_calculate_extract(self) -> None:
        table = TaxTable({"US-CA": "8.25"})
        self.assertEqual(table.calculate("US-CA", Money("100", "USD")).tax, Money("8.25", "USD"))
        self.assertEqual(table.extract("US-CA", Money("108.25", "USD")).net, Money("100.00", "USD"))
        self.assertEqual(
            table.apply("US-CA", Money("100", "USD"), inclusive=True).tax,
            Money("7.62", "USD"),
        )

    def test_table_preserves_currency(self) -> None:
        table = TaxTable({"JP": "10"})
        breakdown = table.calculate("JP", Money("100", "JPY"))
        self.assertEqual(breakdown.tax, Money("10", "JPY"))
        self.assertEqual(breakdown.gross.currency.code, "JPY")

    def test_table_rejects_invalid_region_codes(self) -> None:
        for region in ("", "U", "US CA", "US/CA", "x" * 33, 123):
            with self.subTest(region=region):
                with self.assertRaises(BillingValidationError):
                    TaxTable().resolve(region)  # type: ignore[arg-type]

    def test_table_rejects_invalid_default(self) -> None:
        with self.assertRaises(BillingValidationError):
            TaxTable(default="5")  # type: ignore[arg-type]

    def test_table_rejects_non_mapping_rates(self) -> None:
        with self.assertRaises(BillingValidationError):
            TaxTable([("US", "5")])  # type: ignore[arg-type]

    def test_table_registers_invalid_rate_through_validation(self) -> None:
        table = TaxTable()
        with self.assertRaises(InvalidTaxRateError):
            table.register("US", "101")

    def test_table_can_use_default_without_explicit_rates(self) -> None:
        table = TaxTable(default=Tax("15", "Global"))
        self.assertEqual(table.calculate("ZZ", Money("100", "EUR")).tax, Money("15.00", "EUR"))


if __name__ == "__main__":
    unittest.main()
