"""Tests for FlowForge billing money, currency, rounding, and serialization."""

from __future__ import annotations

import json
import unittest
from dataclasses import FrozenInstanceError
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    ROUND_UP,
    Decimal,
)

from flowforge.billing import (
    DEFAULT_ROUNDING,
    ROUNDING_MODES,
    SUPPORTED_CURRENCIES,
    BillingValidationError,
    Currency,
    CurrencyMismatchError,
    InvalidRoundingModeError,
    Money,
    UnsupportedCurrencyError,
    ensure_decimal,
    quantize_decimal,
    resolve_currency,
    validate_rounding,
)


class CurrencyTests(unittest.TestCase):
    def test_currency_normalizes_lowercase_code(self) -> None:
        currency = Currency("usd")
        self.assertEqual(currency.code, "USD")
        self.assertEqual(currency.minor_units, 2)
        self.assertEqual(currency.symbol, "USD")

    def test_currency_keeps_explicit_symbol(self) -> None:
        self.assertEqual(Currency("EUR", 2, "€").symbol, "€")

    def test_currency_rejects_malformed_code(self) -> None:
        for code in ("US", "USDD", "U1D", "", 123, None):
            with self.subTest(code=code):
                with self.assertRaises(UnsupportedCurrencyError):
                    Currency(code)  # type: ignore[arg-type]

    def test_currency_rejects_invalid_minor_units(self) -> None:
        for units in (-1, 5, 2.5, True, "2"):
            with self.subTest(units=units):
                with self.assertRaises(BillingValidationError):
                    Currency("USD", units)  # type: ignore[arg-type]

    def test_currency_rejects_non_string_symbol(self) -> None:
        with self.assertRaises(BillingValidationError):
            Currency("USD", 2, 1)  # type: ignore[arg-type]

    def test_currency_quantum_by_precision(self) -> None:
        self.assertEqual(Currency("JPY", 0).quantum, Decimal("1"))
        self.assertEqual(Currency("USD", 2).quantum, Decimal("0.01"))
        self.assertEqual(Currency("KWD", 3).quantum, Decimal("0.001"))

    def test_currency_to_dict(self) -> None:
        self.assertEqual(
            Currency("USD", 2, "$").to_dict(),
            {"code": "USD", "minor_units": 2, "symbol": "$"},
        )

    def test_currency_from_code_uses_registry(self) -> None:
        self.assertEqual(Currency.from_code("jpy").code, "JPY")
        self.assertEqual(Currency.from_code("JPY").minor_units, 0)

    def test_currency_from_code_rejects_unknown(self) -> None:
        with self.assertRaises(UnsupportedCurrencyError) as captured:
            Currency.from_code("ZZZ")
        self.assertIn("supported", captured.exception.details)

    def test_supported_currency_registry_contents(self) -> None:
        self.assertEqual(SUPPORTED_CURRENCIES["USD"].minor_units, 2)
        self.assertEqual(SUPPORTED_CURRENCIES["JPY"].minor_units, 0)
        self.assertEqual(SUPPORTED_CURRENCIES["KWD"].minor_units, 3)
        self.assertEqual(SUPPORTED_CURRENCIES["KRW"].minor_units, 0)

    def test_supported_currency_registry_is_read_only(self) -> None:
        with self.assertRaises(TypeError):
            SUPPORTED_CURRENCIES["XXX"] = Currency("XXX")  # type: ignore[index]

    def test_resolve_currency_accepts_instance_and_string(self) -> None:
        custom = Currency("USD", 2, "$")
        self.assertIs(resolve_currency(custom), custom)
        self.assertEqual(resolve_currency(" eur ").code, "EUR")

    def test_resolve_currency_rejects_unknown_and_non_string(self) -> None:
        for value in ("ZZZ", 123, None):
            with self.subTest(value=value):
                with self.assertRaises(UnsupportedCurrencyError):
                    resolve_currency(value)  # type: ignore[arg-type]


class DecimalHelperTests(unittest.TestCase):
    def test_ensure_decimal_accepts_decimal_int_and_string(self) -> None:
        self.assertEqual(ensure_decimal(Decimal("1.25")), Decimal("1.25"))
        self.assertEqual(ensure_decimal(7), Decimal("7"))
        self.assertEqual(ensure_decimal(" 12.340 "), Decimal("12.340"))

    def test_ensure_decimal_rejects_float(self) -> None:
        with self.assertRaises(BillingValidationError) as captured:
            ensure_decimal(1.5)
        self.assertEqual(captured.exception.details["value_type"], "float")

    def test_ensure_decimal_rejects_bool(self) -> None:
        for value in (True, False):
            with self.subTest(value=value):
                with self.assertRaises(BillingValidationError):
                    ensure_decimal(value)

    def test_ensure_decimal_rejects_empty_and_invalid_strings(self) -> None:
        for value in ("", "   ", "abc", "1,000"):
            with self.subTest(value=value):
                with self.assertRaises(BillingValidationError):
                    ensure_decimal(value)

    def test_ensure_decimal_rejects_non_finite_values(self) -> None:
        for value in (Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), "NaN", "Infinity"):
            with self.subTest(value=value):
                with self.assertRaises(BillingValidationError):
                    ensure_decimal(value)

    def test_ensure_decimal_rejects_other_types(self) -> None:
        for value in (None, [], {}):
            with self.subTest(value=value):
                with self.assertRaises(BillingValidationError):
                    ensure_decimal(value)  # type: ignore[arg-type]

    def test_rounding_modes_contains_all_standard_modes(self) -> None:
        self.assertEqual(DEFAULT_ROUNDING, ROUND_HALF_EVEN)
        for mode in (
            ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_HALF_DOWN, ROUND_DOWN,
            ROUND_UP, ROUND_CEILING, ROUND_FLOOR, "ROUND_05UP",
        ):
            with self.subTest(mode=mode):
                self.assertEqual(validate_rounding(mode), mode)
                self.assertIn(mode, ROUNDING_MODES)

    def test_validate_rounding_rejects_unknown_and_non_string(self) -> None:
        for mode in ("ROUND_BOGUS", "", None, 1):
            with self.subTest(mode=mode):
                with self.assertRaises(InvalidRoundingModeError):
                    validate_rounding(mode)  # type: ignore[arg-type]

    def test_quantize_decimal_respects_minor_units_and_mode(self) -> None:
        self.assertEqual(quantize_decimal(Decimal("1.005"), 2, ROUND_HALF_UP), Decimal("1.01"))
        self.assertEqual(quantize_decimal(Decimal("1.005"), 2, ROUND_HALF_EVEN), Decimal("1.00"))
        self.assertEqual(quantize_decimal(Decimal("1.5"), 0, ROUND_HALF_EVEN), Decimal("2"))
        self.assertEqual(quantize_decimal(Decimal("1.2345"), 3, ROUND_DOWN), Decimal("1.234"))


class MoneyConstructionTests(unittest.TestCase):
    def test_money_accepts_decimal_int_and_string(self) -> None:
        self.assertEqual(Money(Decimal("10.00"), "USD").amount, Decimal("10.00"))
        self.assertEqual(Money(10, "USD").amount, Decimal("10.00"))
        self.assertEqual(Money("10.5", "USD").amount, Decimal("10.50"))

    def test_money_rejects_float_amount(self) -> None:
        with self.assertRaises(BillingValidationError):
            Money(10.5, "USD")  # type: ignore[arg-type]

    def test_money_rejects_bool_and_non_finite_amount(self) -> None:
        for value in (True, Decimal("NaN"), Decimal("Infinity"), "not-a-number"):
            with self.subTest(value=value):
                with self.assertRaises(BillingValidationError):
                    Money(value, "USD")  # type: ignore[arg-type]

    def test_money_rounds_default_half_even(self) -> None:
        self.assertEqual(Money("1.005", "USD").amount, Decimal("1.00"))
        self.assertEqual(Money("1.015", "USD").amount, Decimal("1.02"))

    def test_money_rounds_with_explicit_modes(self) -> None:
        self.assertEqual(Money("1.005", "USD", rounding=ROUND_HALF_UP).amount, Decimal("1.01"))
        self.assertEqual(Money("1.005", "USD", rounding=ROUND_HALF_DOWN).amount, Decimal("1.00"))
        self.assertEqual(Money("1.001", "USD", rounding=ROUND_UP).amount, Decimal("1.01"))
        self.assertEqual(Money("1.009", "USD", rounding=ROUND_DOWN).amount, Decimal("1.00"))

    def test_money_rounds_negative_with_floor_and_ceiling(self) -> None:
        self.assertEqual(Money("-1.001", "USD", rounding=ROUND_FLOOR).amount, Decimal("-1.01"))
        self.assertEqual(Money("-1.001", "USD", rounding=ROUND_CEILING).amount, Decimal("-1.00"))

    def test_money_currency_precision_zero_and_three_decimals(self) -> None:
        self.assertEqual(Money("1234.5", "JPY").amount, Decimal("1234"))
        self.assertEqual(Money("1234.5", "JPY", rounding=ROUND_HALF_UP).amount, Decimal("1235"))
        self.assertEqual(Money("1.2345", "KWD").amount, Decimal("1.234"))

    def test_money_normalizes_currency_string(self) -> None:
        self.assertEqual(Money("1.00", "usd").currency.code, "USD")

    def test_money_rejects_unknown_currency(self) -> None:
        with self.assertRaises(UnsupportedCurrencyError):
            Money("1.00", "ZZZ")

    def test_money_rejects_invalid_rounding(self) -> None:
        with self.assertRaises(InvalidRoundingModeError):
            Money("1.00", "USD", rounding="BAD")

    def test_money_is_immutable(self) -> None:
        money = Money("1.00", "USD")
        with self.assertRaises(FrozenInstanceError):
            money.amount = Decimal("2.00")  # type: ignore[misc]

    def test_money_zero_and_predicates(self) -> None:
        zero = Money.zero("EUR")
        self.assertTrue(zero.is_zero)
        self.assertFalse(zero.is_positive)
        self.assertFalse(zero.is_negative)
        self.assertEqual(zero.currency.code, "EUR")
        self.assertTrue(Money("1", "USD").is_positive)
        self.assertTrue(Money("-1", "USD").is_negative)

    def test_money_equality_and_hash_ignore_scale(self) -> None:
        first = Money("1.0", "USD")
        second = Money("1.00", "USD")
        self.assertEqual(first, second)
        self.assertEqual(len({first, second}), 1)
        self.assertNotEqual(first, Money("1.00", "EUR"))

    def test_money_minor_units_property(self) -> None:
        self.assertEqual(Money("1", "JPY").minor_units, 0)
        self.assertEqual(Money("1", "KWD").minor_units, 3)


class MoneyArithmeticTests(unittest.TestCase):
    def test_money_add_and_subtract(self) -> None:
        self.assertEqual(Money("10.00", "USD") + Money("2.50", "USD"), Money("12.50", "USD"))
        self.assertEqual(Money("10.00", "USD") - Money("2.50", "USD"), Money("7.50", "USD"))
        self.assertEqual(Money("10.00", "USD").add(Money("1.00", "USD")), Money("11.00", "USD"))
        self.assertEqual(Money("10.00", "USD").subtract(Money("1.00", "USD")), Money("9.00", "USD"))

    def test_money_add_currency_mismatch(self) -> None:
        with self.assertRaises(CurrencyMismatchError) as captured:
            Money("1.00", "USD") + Money("1.00", "EUR")
        self.assertEqual(captured.exception.expected, "USD")
        self.assertEqual(captured.exception.actual, "EUR")

    def test_money_subtract_currency_mismatch(self) -> None:
        with self.assertRaises(CurrencyMismatchError):
            Money("1.00", "USD").subtract(Money("1.00", "EUR"))

    def test_money_add_non_money_raises_validation_error(self) -> None:
        with self.assertRaises(BillingValidationError):
            Money("1.00", "USD").add("1.00")  # type: ignore[arg-type]

    def test_money_dunder_add_non_money_returns_not_implemented(self) -> None:
        with self.assertRaises(TypeError):
            Money("1.00", "USD") + "1.00"  # type: ignore[operator]

    def test_money_multiply_decimal_int_and_string(self) -> None:
        money = Money("10.00", "USD")
        self.assertEqual(money * Decimal("1.5"), Money("15.00", "USD"))
        self.assertEqual(money * 3, Money("30.00", "USD"))
        self.assertEqual(money * "0.25", Money("2.50", "USD"))
        self.assertEqual(Decimal("0.5") * money, Money("5.00", "USD"))

    def test_money_multiply_rounds_half_even_by_default(self) -> None:
        self.assertEqual(Money("0.01", "USD") * "0.5", Money("0.00", "USD"))
        self.assertEqual(Money("0.03", "USD") * "0.5", Money("0.02", "USD"))

    def test_money_multiply_accepts_rounding_mode(self) -> None:
        money = Money("0.03", "USD")
        self.assertEqual(money.multiply("0.5", rounding=ROUND_UP), Money("0.02", "USD"))
        self.assertEqual(Money("0.01", "USD").multiply("0.5", rounding=ROUND_HALF_UP), Money("0.01", "USD"))

    def test_money_multiply_rejects_float(self) -> None:
        with self.assertRaises(BillingValidationError):
            Money("10.00", "USD") * 1.5  # type: ignore[operator]

    def test_money_divide_and_ratio(self) -> None:
        self.assertEqual(Money("10.00", "USD") / 4, Money("2.50", "USD"))
        self.assertEqual(Money("10.00", "USD").divide("3"), Money("3.33", "USD"))
        self.assertEqual(Money("10.00", "USD").ratio(Money("2.00", "USD")), Decimal("5"))

    def test_money_divide_by_zero(self) -> None:
        with self.assertRaises(BillingValidationError):
            Money("10.00", "USD") / 0
        with self.assertRaises(BillingValidationError):
            Money("10.00", "USD").ratio(Money.zero("USD"))

    def test_money_ratio_currency_mismatch(self) -> None:
        with self.assertRaises(CurrencyMismatchError):
            Money("10.00", "USD").ratio(Money("2.00", "EUR"))

    def test_money_neg_pos_abs(self) -> None:
        money = Money("-10.00", "USD")
        self.assertEqual(-money, Money("10.00", "USD"))
        self.assertEqual(+money, money)
        self.assertEqual(abs(money), Money("10.00", "USD"))

    def test_money_comparisons(self) -> None:
        low = Money("1.00", "USD")
        high = Money("2.00", "USD")
        self.assertTrue(low < high)
        self.assertTrue(low <= high)
        self.assertTrue(high > low)
        self.assertTrue(high >= low)
        self.assertFalse(low > high)

    def test_money_comparison_currency_mismatch(self) -> None:
        with self.assertRaises(CurrencyMismatchError):
            Money("1.00", "USD") < Money("2.00", "EUR")  # type: ignore[operator]

    def test_money_total_and_builtin_sum(self) -> None:
        items = [Money("1.00", "USD"), Money("2.50", "USD"), Money("0.50", "USD")]
        self.assertEqual(Money.total(items), Money("4.00", "USD"))
        self.assertEqual(sum(items), Money("4.00", "USD"))

    def test_money_total_empty_uses_requested_currency(self) -> None:
        self.assertEqual(Money.total((), currency="JPY"), Money.zero("JPY"))
        self.assertEqual(Money.total(()) , Money.zero("USD"))

    def test_money_total_rejects_currency_mismatch(self) -> None:
        with self.assertRaises(CurrencyMismatchError):
            Money.total([Money("1.00", "USD"), Money("1.00", "EUR")])
        with self.assertRaises(CurrencyMismatchError):
            Money.total([Money("1.00", "USD")], currency="EUR")


class MoneyFormattingTests(unittest.TestCase):
    def test_format_default_symbol_grouping(self) -> None:
        self.assertEqual(Money("1234.56", "USD").format(), "$1,234.56")

    def test_format_negative(self) -> None:
        self.assertEqual(Money("-1234.56", "USD").format(), "-$1,234.56")

    def test_format_without_symbol(self) -> None:
        self.assertEqual(Money("1234.56", "USD").format(symbol=False), "1,234.56")

    def test_format_include_code_with_symbol(self) -> None:
        self.assertEqual(Money("1234.56", "USD").format(include_code=True), "$1,234.56 USD")

    def test_format_code_only(self) -> None:
        self.assertEqual(
            Money("1234.56", "USD").format(symbol=False, include_code=True),
            "USD 1,234.56",
        )

    def test_format_without_grouping(self) -> None:
        self.assertEqual(Money("1234567.89", "USD").format(grouping=False), "$1234567.89")

    def test_format_decimal_places_override(self) -> None:
        self.assertEqual(Money("1234.56", "USD").format(decimal_places=0), "$1,235")
        self.assertEqual(Money("1234.56", "USD").format(decimal_places=3), "$1,234.560")

    def test_format_zero_decimal_currency(self) -> None:
        self.assertEqual(Money("1234.5", "JPY").format(), "¥1,234")
        self.assertEqual(
            Money("1234.5", "JPY", rounding=ROUND_HALF_UP).format(),
            "¥1,235",
        )

    def test_format_three_decimal_currency(self) -> None:
        self.assertEqual(Money("1.2345", "KWD").format(), "KD1.234")

    def test_format_negative_rounding_to_zero_has_no_sign(self) -> None:
        self.assertEqual(Money("-0.004", "USD", rounding=ROUND_DOWN).format(), "$0.00")

    def test_format_rejects_invalid_decimal_places(self) -> None:
        for places in (-1, 5, True, "2"):
            with self.subTest(places=places):
                with self.assertRaises(BillingValidationError):
                    Money("1.00", "USD").format(decimal_places=places)  # type: ignore[arg-type]

    def test_str_uses_default_format(self) -> None:
        self.assertEqual(str(Money("12.30", "EUR")), "€12.30")


class MoneySerializationTests(unittest.TestCase):
    def test_to_dict_uses_exact_decimal_string(self) -> None:
        self.assertEqual(
            Money("1234.50", "USD").to_dict(),
            {"amount": "1234.50", "currency": "USD", "minor_units": 2},
        )

    def test_to_json_is_deterministic(self) -> None:
        money = Money("10.00", "EUR")
        self.assertEqual(
            money.to_json(),
            '{"amount":"10.00","currency":"EUR","minor_units":2}',
        )
        self.assertEqual(json.loads(money.to_json()), money.to_dict())

    def test_from_dict_roundtrip(self) -> None:
        money = Money("1234.56", "JPY")
        self.assertEqual(Money.from_dict(money.to_dict()), money)

    def test_from_json_roundtrip(self) -> None:
        money = Money("1234.56", "KWD")
        self.assertEqual(Money.from_json(money.to_json()), money)

    def test_from_dict_rejects_missing_keys_and_non_mapping(self) -> None:
        for payload in ({}, {"amount": "1.00"}, {"currency": "USD"}, "not-a-map", []):
            with self.subTest(payload=payload):
                with self.assertRaises(BillingValidationError):
                    Money.from_dict(payload)  # type: ignore[arg-type]

    def test_from_dict_rejects_float_amount(self) -> None:
        with self.assertRaises(BillingValidationError):
            Money.from_dict({"amount": 1.5, "currency": "USD"})

    def test_from_dict_rejects_invalid_field_types(self) -> None:
        for payload in (
            {"amount": [], "currency": "USD"},
            {"amount": "1.00", "currency": 1},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(BillingValidationError):
                    Money.from_dict(payload)  # type: ignore[arg-type]

    def test_from_json_rejects_invalid_json_and_non_object(self) -> None:
        for payload in ("{", "[]", "null", "123"):
            with self.subTest(payload=payload):
                with self.assertRaises(BillingValidationError):
                    Money.from_json(payload)

    def test_from_json_rejects_non_string(self) -> None:
        with self.assertRaises(BillingValidationError):
            Money.from_json(None)  # type: ignore[arg-type]

    def test_from_dict_rounds_with_default_mode(self) -> None:
        self.assertEqual(
            Money.from_dict({"amount": "10.005", "currency": "USD"}),
            Money("10.00", "USD"),
        )


if __name__ == "__main__":
    unittest.main()
