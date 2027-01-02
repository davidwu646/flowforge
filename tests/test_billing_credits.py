"""Tests for FlowForge billing credits: grants, FIFO consumption, and expiry."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from flowforge.billing import (
    BillingValidationError,
    CreditApplication,
    CreditConsumption,
    CreditLedger,
    CreditLot,
    CreditValidationError,
    CurrencyMismatchError,
    InsufficientCreditsError,
    Money,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


class CreditLotTests(unittest.TestCase):
    def test_lot_valid_and_properties(self) -> None:
        lot = CreditLot("lot-1", "acct", Money("10.00", "USD"), Money("4.00", "USD"), T0)
        self.assertEqual(lot.currency.code, "USD")
        self.assertFalse(lot.is_exhausted)
        self.assertIsNone(lot.expires_at)
        self.assertIsNone(lot.note)

    def test_lot_exhausted_property(self) -> None:
        lot = CreditLot("lot-1", "acct", Money("10.00", "USD"), Money.zero("USD"), T0)
        self.assertTrue(lot.is_exhausted)

    def test_lot_rejects_invalid_ids(self) -> None:
        with self.assertRaises(BillingValidationError):
            CreditLot("bad id", "acct", Money("10.00", "USD"), Money("10.00", "USD"), T0)
        with self.assertRaises(BillingValidationError):
            CreditLot("lot-1", "bad id", Money("10.00", "USD"), Money("10.00", "USD"), T0)

    def test_lot_rejects_invalid_initial_and_remaining(self) -> None:
        cases = (
            (Money.zero("USD"), Money.zero("USD")),
            (Money("-1.00", "USD"), Money("-1.00", "USD")),
            ("10.00", "10.00"),
            (Money("10.00", "USD"), Money("-1.00", "USD")),
            (Money("10.00", "USD"), Money("11.00", "USD")),
            (Money("10.00", "USD"), Money("10.00", "EUR")),
        )
        for initial, remaining in cases:
            with self.subTest(initial=initial, remaining=remaining):
                with self.assertRaises((CreditValidationError, CurrencyMismatchError, BillingValidationError)):
                    CreditLot("lot-1", "acct", initial, remaining, T0)  # type: ignore[arg-type]

    def test_lot_normalizes_naive_timestamps(self) -> None:
        lot = CreditLot(
            "lot-1",
            "acct",
            Money("10.00", "USD"),
            Money("10.00", "USD"),
            datetime(2026, 1, 1),
            expires_at=datetime(2026, 2, 1),
        )
        self.assertEqual(lot.granted_at.tzinfo, UTC)
        self.assertEqual(lot.expires_at.tzinfo, UTC)

    def test_lot_rejects_expiry_not_after_grant(self) -> None:
        for expiry in (T0, T0 - timedelta(seconds=1)):
            with self.subTest(expiry=expiry):
                with self.assertRaises(CreditValidationError):
                    CreditLot("lot-1", "acct", Money("10.00", "USD"), Money("10.00", "USD"), T0, expires_at=expiry)

    def test_lot_rejects_invalid_note(self) -> None:
        for note in ("x" * 257, 123):
            with self.subTest(note=note):
                with self.assertRaises(CreditValidationError):
                    CreditLot("lot-1", "acct", Money("10.00", "USD"), Money("10.00", "USD"), T0, note=note)  # type: ignore[arg-type]

    def test_lot_is_expired_boundary(self) -> None:
        lot = CreditLot(
            "lot-1", "acct", Money("10.00", "USD"), Money("10.00", "USD"), T0,
            expires_at=T0 + timedelta(days=10),
        )
        self.assertFalse(lot.is_expired(T0))
        self.assertFalse(lot.is_expired(T0 + timedelta(days=10) - timedelta(seconds=1)))
        self.assertTrue(lot.is_expired(T0 + timedelta(days=10)))
        self.assertTrue(lot.is_expired(T0 + timedelta(days=11)))

    def test_lot_without_expiry_never_expires(self) -> None:
        lot = CreditLot("lot-1", "acct", Money("10.00", "USD"), Money("10.00", "USD"), T0)
        self.assertFalse(lot.is_expired(T0 + timedelta(days=10000)))

    def test_lot_available_amount_respects_expiry(self) -> None:
        lot = CreditLot(
            "lot-1", "acct", Money("10.00", "USD"), Money("7.00", "USD"), T0,
            expires_at=T0 + timedelta(days=1),
        )
        self.assertEqual(lot.available_amount(T0), Money("7.00", "USD"))
        self.assertEqual(lot.available_amount(T0 + timedelta(days=1)), Money.zero("USD"))

    def test_lot_to_dict(self) -> None:
        lot = CreditLot(
            "lot-1", "acct", Money("10.00", "USD"), Money("7.00", "USD"), T0,
            expires_at=T0 + timedelta(days=1), note="promo",
        )
        payload = lot.to_dict()
        self.assertEqual(payload["lot_id"], "lot-1")
        self.assertEqual(payload["remaining_amount"]["amount"], "7.00")
        self.assertEqual(payload["note"], "promo")
        self.assertIsNotNone(payload["expires_at"])


class CreditGrantTests(unittest.TestCase):
    def test_grant_generates_sequential_lot_ids(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        first = ledger.grant("acct", Money("10.00", "USD"))
        second = ledger.grant("acct", Money("5.00", "USD"))
        self.assertEqual(first.lot_id, "CRD-000001")
        self.assertEqual(second.lot_id, "CRD-000002")
        self.assertEqual(first.remaining_amount, Money("10.00", "USD"))
        self.assertEqual(second.granted_at, T0)

    def test_grant_custom_lot_id_and_duplicate_rejected(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        lot = ledger.grant("acct", Money("10.00", "USD"), lot_id="promo-1")
        self.assertEqual(lot.lot_id, "promo-1")
        with self.assertRaises(CreditValidationError):
            ledger.grant("acct", Money("10.00", "USD"), lot_id="promo-1")

    def test_grant_auto_ids_skip_used_custom_ids(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("1.00", "USD"), lot_id="CRD-000001")
        generated = ledger.grant("acct", Money("1.00", "USD"))
        self.assertEqual(generated.lot_id, "CRD-000002")

    def test_grant_rejects_non_positive_or_non_money(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        for amount in (Money.zero("USD"), Money("-1.00", "USD"), "10.00"):
            with self.subTest(amount=amount):
                with self.assertRaises(CreditValidationError):
                    ledger.grant("acct", amount)  # type: ignore[arg-type]

    def test_grant_rejects_expiry_not_after_grant(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        with self.assertRaises(CreditValidationError):
            ledger.grant("acct", Money("1.00", "USD"), granted_at=T0, expires_at=T0)
        with self.assertRaises(CreditValidationError):
            ledger.grant("acct", Money("1.00", "USD"), granted_at=T0, expires_at=T0 - timedelta(days=1))

    def test_grant_accepts_naive_and_explicit_timestamps(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        lot = ledger.grant(
            "acct",
            Money("1.00", "USD"),
            granted_at=datetime(2026, 1, 2),
            expires_at=datetime(2026, 1, 10),
        )
        self.assertEqual(lot.granted_at, datetime(2026, 1, 2, tzinfo=UTC))
        self.assertEqual(lot.expires_at, datetime(2026, 1, 10, tzinfo=UTC))

    def test_grant_uses_injected_clock(self) -> None:
        clock = FakeClock()
        ledger = CreditLedger(clock=clock)
        clock.advance(days=3)
        lot = ledger.grant("acct", Money("1.00", "USD"))
        self.assertEqual(lot.granted_at, T0 + timedelta(days=3))

    def test_grant_enforces_single_currency_per_account(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"))
        with self.assertRaises(CurrencyMismatchError):
            ledger.grant("acct", Money("10.00", "EUR"))
        other_account = ledger.grant("acct-2", Money("10.00", "EUR"))
        self.assertEqual(other_account.currency.code, "EUR")

    def test_grant_validates_account_note_and_clock(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        with self.assertRaises(BillingValidationError):
            ledger.grant("bad id", Money("1.00", "USD"))
        with self.assertRaises(CreditValidationError):
            ledger.grant("acct", Money("1.00", "USD"), note="x" * 257)
        with self.assertRaises(CreditValidationError):
            ledger.grant("acct", Money("1.00", "USD"), note=123)  # type: ignore[arg-type]
        with self.assertRaises(BillingValidationError):
            CreditLedger(clock="not-callable")  # type: ignore[arg-type]

    def test_granted_total_queries(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        self.assertEqual(ledger.granted_total("missing"), Money.zero("USD"))
        self.assertEqual(ledger.granted_total("missing", currency="JPY"), Money.zero("JPY"))
        ledger.grant("acct", Money("10.00", "USD"))
        ledger.grant("acct", Money("5.00", "USD"))
        self.assertEqual(ledger.granted_total("acct"), Money("15.00", "USD"))
        with self.assertRaises(CurrencyMismatchError):
            ledger.granted_total("acct", currency="EUR")


class CreditQueryTests(unittest.TestCase):
    def test_lots_are_fifo_by_granted_at_then_id(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("3.00", "USD"), granted_at=T0 + timedelta(days=2), lot_id="c")
        ledger.grant("acct", Money("1.00", "USD"), granted_at=T0, lot_id="b")
        ledger.grant("acct", Money("2.00", "USD"), granted_at=T0, lot_id="a")
        self.assertEqual([lot.lot_id for lot in ledger.lots("acct")], ["a", "b", "c"])

    def test_lots_filter_expired(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("1.00", "USD"), expires_at=T0 + timedelta(days=1))
        ledger.grant("acct", Money("2.00", "USD"), expires_at=T0 + timedelta(days=5))
        active = ledger.lots("acct", include_expired=False, now=T0 + timedelta(days=1))
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].remaining_amount, Money("2.00", "USD"))

    def test_available_lots_excludes_expired_and_exhausted(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("2.00", "USD"), lot_id="a")
        ledger.grant("acct", Money("3.00", "USD"), lot_id="b", expires_at=T0 + timedelta(days=2))
        ledger.consume("acct", Money("2.00", "USD"), now=T0)
        lots = ledger.available_lots("acct", now=T0)
        self.assertEqual([lot.lot_id for lot in lots], ["b"])
        self.assertEqual(ledger.available_lots("acct", now=T0 + timedelta(days=2)), ())

    def test_balance_unknown_account_returns_zero(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        self.assertEqual(ledger.balance("missing"), Money.zero("USD"))
        self.assertEqual(ledger.balance("missing", currency="EUR"), Money.zero("EUR"))

    def test_balance_excludes_expired_lots(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"), expires_at=T0 + timedelta(days=5))
        ledger.grant("acct", Money("5.00", "USD"))
        self.assertEqual(ledger.balance("acct", now=T0), Money("15.00", "USD"))
        self.assertEqual(ledger.balance("acct", now=T0 + timedelta(days=5)), Money("5.00", "USD"))

    def test_balance_currency_mismatch(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"))
        with self.assertRaises(CurrencyMismatchError):
            ledger.balance("acct", currency="EUR")

    def test_balance_reflects_consumption(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"))
        ledger.consume("acct", Money("3.50", "USD"), now=T0)
        self.assertEqual(ledger.balance("acct", now=T0), Money("6.50", "USD"))

    def test_has_sufficient(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"), expires_at=T0 + timedelta(days=2))
        self.assertTrue(ledger.has_sufficient("acct", Money("10.00", "USD"), now=T0))
        self.assertFalse(ledger.has_sufficient("acct", Money("10.01", "USD"), now=T0))
        self.assertFalse(ledger.has_sufficient("acct", Money("1.00", "USD"), now=T0 + timedelta(days=2)))
        self.assertTrue(ledger.has_sufficient("missing", Money.zero("USD"), now=T0))
        with self.assertRaises(CreditValidationError):
            ledger.has_sufficient("acct", Money("-1.00", "USD"))

    def test_account_currency(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        self.assertIsNone(ledger.account_currency("acct"))
        ledger.grant("acct", Money("1.00", "EUR"))
        self.assertEqual(ledger.account_currency("acct").code, "EUR")

    def test_lots_unknown_account_and_invalid_id(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        self.assertEqual(ledger.lots("missing"), ())
        with self.assertRaises(BillingValidationError):
            ledger.lots("bad id")


class CreditConsumptionTests(unittest.TestCase):
    def test_consume_fifo_across_multiple_lots(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"), granted_at=T0, lot_id="first")
        ledger.grant("acct", Money("5.00", "USD"), granted_at=T0 + timedelta(days=1), lot_id="second")
        consumption = ledger.consume("acct", Money("12.00", "USD"), now=T0 + timedelta(days=2))
        self.assertIsInstance(consumption, CreditConsumption)
        self.assertEqual(consumption.requested, Money("12.00", "USD"))
        self.assertEqual(consumption.consumed, Money("12.00", "USD"))
        self.assertEqual(consumption.shortfall, Money.zero("USD"))
        self.assertFalse(consumption.is_partial)
        self.assertEqual(
            [(app.lot_id, app.amount) for app in consumption.applications],
            [("first", Money("10.00", "USD")), ("second", Money("2.00", "USD"))],
        )
        self.assertEqual(consumption.remaining_balance, Money("3.00", "USD"))
        self.assertEqual(consumption.consumed_at, T0 + timedelta(days=2))

    def test_consume_exact_lot_boundary(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"), lot_id="first")
        ledger.grant("acct", Money("5.00", "USD"), lot_id="second", granted_at=T0 + timedelta(days=1))
        consumption = ledger.consume("acct", Money("10.00", "USD"), now=T0)
        self.assertEqual(len(consumption.applications), 1)
        self.assertEqual(consumption.remaining_balance, Money("5.00", "USD"))
        lots = {lot.lot_id: lot for lot in ledger.lots("acct")}
        self.assertTrue(lots["first"].is_exhausted)
        self.assertEqual(lots["second"].remaining_amount, Money("5.00", "USD"))

    def test_consume_skips_expired_earliest_lot(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"), granted_at=T0, lot_id="expired", expires_at=T0 + timedelta(days=1))
        ledger.grant("acct", Money("10.00", "USD"), granted_at=T0 + timedelta(days=1), lot_id="active")
        consumption = ledger.consume("acct", Money("4.00", "USD"), now=T0 + timedelta(days=2))
        self.assertEqual(consumption.applications[0].lot_id, "active")
        self.assertEqual(consumption.remaining_balance, Money("6.00", "USD"))
        expired_lot = next(lot for lot in ledger.lots("acct") if lot.lot_id == "expired")
        self.assertEqual(expired_lot.remaining_amount, Money("10.00", "USD"))

    def test_consume_expiry_boundary_is_inclusive(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"), expires_at=T0 + timedelta(days=1), lot_id="expiring")
        ledger.grant("acct", Money("5.00", "USD"), lot_id="later", granted_at=T0 + timedelta(days=1))
        consumption = ledger.consume("acct", Money("1.00", "USD"), now=T0 + timedelta(days=1))
        self.assertEqual(consumption.applications[0].lot_id, "later")

    def test_consume_insufficient_raises_without_mutation(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("5.00", "USD"))
        with self.assertRaises(InsufficientCreditsError) as captured:
            ledger.consume("acct", Money("6.00", "USD"), now=T0)
        self.assertEqual(captured.exception.details["requested"], "6.00")
        self.assertEqual(captured.exception.details["available"], "5.00")
        self.assertEqual(ledger.balance("acct", now=T0), Money("5.00", "USD"))

    def test_consume_allow_partial(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("5.00", "USD"))
        consumption = ledger.consume("acct", Money("6.00", "USD"), now=T0, allow_partial=True)
        self.assertTrue(consumption.is_partial)
        self.assertEqual(consumption.consumed, Money("5.00", "USD"))
        self.assertEqual(consumption.shortfall, Money("1.00", "USD"))
        self.assertEqual(consumption.remaining_balance, Money.zero("USD"))

    def test_consume_allow_partial_with_no_available(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        consumption = ledger.consume("missing", Money("6.00", "USD"), now=T0, allow_partial=True)
        self.assertEqual(consumption.consumed, Money.zero("USD"))
        self.assertEqual(consumption.applications, ())
        self.assertTrue(consumption.is_partial)
        self.assertEqual(consumption.remaining_balance, Money.zero("USD"))

    def test_consume_multi_lot_exact(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        for index, amount in enumerate(("2.00", "3.00", "4.00")):
            ledger.grant(
                "acct", Money(amount, "USD"), lot_id=f"l{index}",
                granted_at=T0 + timedelta(days=index),
            )
        consumption = ledger.consume("acct", Money("9.00", "USD"), now=T0 + timedelta(days=5))
        self.assertEqual(
            [(app.lot_id, app.amount) for app in consumption.applications],
            [("l0", Money("2.00", "USD")), ("l1", Money("3.00", "USD")), ("l2", Money("4.00", "USD"))],
        )
        self.assertEqual(consumption.remaining_balance, Money.zero("USD"))

    def test_consume_currency_mismatch(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"))
        with self.assertRaises(CurrencyMismatchError):
            ledger.consume("acct", Money("1.00", "EUR"), now=T0)

    def test_consume_validation_errors(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"))
        for amount in (Money.zero("USD"), Money("-1.00", "USD"), "1.00"):
            with self.subTest(amount=amount):
                with self.assertRaises(CreditValidationError):
                    ledger.consume("acct", amount)  # type: ignore[arg-type]
        with self.assertRaises(CreditValidationError):
            ledger.consume("acct", Money("1.00", "USD"), allow_partial="yes")  # type: ignore[arg-type]
        with self.assertRaises(BillingValidationError):
            ledger.consume("bad id", Money("1.00", "USD"))

    def test_consume_uses_clock_when_now_omitted(self) -> None:
        clock = FakeClock()
        ledger = CreditLedger(clock=clock)
        ledger.grant("acct", Money("5.00", "USD"), expires_at=T0 + timedelta(days=1))
        clock.advance(days=2)
        with self.assertRaises(InsufficientCreditsError):
            ledger.consume("acct", Money("1.00", "USD"))

    def test_application_and_consumption_fields(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("5.00", "USD"), expires_at=T0 + timedelta(days=5), lot_id="a")
        consumption = ledger.consume("acct", Money("2.00", "USD"), now=T0)
        application = consumption.applications[0]
        self.assertIsInstance(application, CreditApplication)
        self.assertEqual(application.lot_id, "a")
        self.assertEqual(application.amount, Money("2.00", "USD"))
        self.assertEqual(application.expires_at, T0 + timedelta(days=5))


class CreditExpiryTests(unittest.TestCase):
    def test_expire_zeroes_expired_lots_and_returns_total(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"), lot_id="old", expires_at=T0 + timedelta(days=2))
        ledger.grant("acct", Money("5.00", "USD"), lot_id="new", expires_at=T0 + timedelta(days=10))
        expired = ledger.expire("acct", now=T0 + timedelta(days=3))
        self.assertEqual(expired, Money("10.00", "USD"))
        lots = {lot.lot_id: lot for lot in ledger.lots("acct")}
        self.assertEqual(lots["old"].remaining_amount, Money.zero("USD"))
        self.assertEqual(lots["new"].remaining_amount, Money("5.00", "USD"))
        self.assertEqual(ledger.balance("acct", now=T0 + timedelta(days=3)), Money("5.00", "USD"))

    def test_expire_boundary_and_repeat_call(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"), expires_at=T0 + timedelta(days=1))
        self.assertEqual(ledger.expire("acct", now=T0), Money.zero("USD"))
        self.assertEqual(ledger.expire("acct", now=T0 + timedelta(days=1)), Money("10.00", "USD"))
        self.assertEqual(ledger.expire("acct", now=T0 + timedelta(days=2)), Money.zero("USD"))

    def test_expire_no_lots_and_currency_override(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        self.assertEqual(ledger.expire("missing", now=T0), Money.zero("USD"))
        self.assertEqual(ledger.expire("missing", now=T0, currency="EUR"), Money.zero("EUR"))

    def test_expire_currency_mismatch(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"))
        with self.assertRaises(CurrencyMismatchError):
            ledger.expire("acct", now=T0, currency="EUR")

    def test_expire_does_not_touch_unexpired(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("10.00", "USD"), expires_at=T0 + timedelta(days=5))
        self.assertEqual(ledger.expire("acct", now=T0 + timedelta(days=4)), Money.zero("USD"))
        self.assertEqual(ledger.balance("acct", now=T0 + timedelta(days=4)), Money("10.00", "USD"))

    def test_expired_lot_cannot_be_consumed_after_sweep(self) -> None:
        ledger = CreditLedger(clock=lambda: T0)
        ledger.grant("acct", Money("5.00", "USD"), expires_at=T0 + timedelta(days=1))
        ledger.expire("acct", now=T0 + timedelta(days=2))
        with self.assertRaises(InsufficientCreditsError):
            ledger.consume("acct", Money("1.00", "USD"), now=T0 + timedelta(days=2))


if __name__ == "__main__":
    unittest.main()
