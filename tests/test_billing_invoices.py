"""Tests for FlowForge billing invoices, payments, states, and numbering."""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from flowforge.billing import (
    ALLOWED_TRANSITIONS,
    DEFAULT_INVOICE_NUMBER_GENERATOR,
    BillingValidationError,
    CurrencyMismatchError,
    FixedDiscount,
    InvalidInvoiceStateError,
    InvalidInvoiceTransitionError,
    Invoice,
    InvoiceLine,
    InvoiceLineKind,
    InvoiceNumberGenerator,
    InvoicePaymentError,
    InvoiceStatus,
    InvoiceValidationError,
    LineItem,
    LineKind,
    Money,
    OverpaymentError,
    Payment,
    PercentageDiscount,
    PricingPlan,
    PricingTier,
    RatingEngine,
    Tax,
    UsageRecord,
)

UTC = timezone.utc
ISSUE = date(2026, 1, 1)
DUE = date(2026, 1, 31)


def make_invoice(*, lines: tuple[InvoiceLine, ...] | None = None, **kwargs: object) -> Invoice:
    default_lines = (
        InvoiceLine("Service", Money("100.00", "USD"), tax=Money("8.25", "USD")),
    )
    return Invoice(
        "acct-1",
        lines=default_lines if lines is None else lines,
        issue_date=ISSUE,
        due_date=DUE,
        number="INV-TEST-1",
        **kwargs,  # type: ignore[arg-type]
    )


class InvoiceLineTests(unittest.TestCase):
    def test_charge_line_defaults(self) -> None:
        line = InvoiceLine("Service", Money("10.00", "USD"))
        self.assertEqual(line.kind, InvoiceLineKind.CHARGE)
        self.assertEqual(line.quantity, Decimal("1"))
        self.assertIsNone(line.tax)
        self.assertEqual(line.tax_amount, Money.zero("USD"))
        self.assertEqual(line.total, Money("10.00", "USD"))

    def test_line_with_tax_quantity_and_unit_price(self) -> None:
        line = InvoiceLine(
            "Usage",
            Money("10.00", "USD"),
            tax=Money("0.83", "USD"),
            quantity="2.5",
            unit_price=Money("4.00", "USD"),
        )
        self.assertEqual(line.quantity, Decimal("2.5"))
        self.assertEqual(line.total, Money("10.83", "USD"))
        self.assertEqual(line.tax_amount, Money("0.83", "USD"))

    def test_line_coerces_kind_string(self) -> None:
        line = InvoiceLine("Discount", Money("-1.00", "USD"), kind="discount")  # type: ignore[arg-type]
        self.assertEqual(line.kind, InvoiceLineKind.DISCOUNT)

    def test_line_rejects_empty_or_non_string_description(self) -> None:
        for description in ("", "   ", 123):
            with self.subTest(description=description):
                with self.assertRaises(InvoiceValidationError):
                    InvoiceLine(description, Money("1.00", "USD"))  # type: ignore[arg-type]

    def test_line_rejects_non_money_amount(self) -> None:
        with self.assertRaises(InvoiceValidationError):
            InvoiceLine("Service", "10.00")  # type: ignore[arg-type]

    def test_line_rejects_negative_charge_and_positive_discount(self) -> None:
        with self.assertRaises(InvoiceValidationError):
            InvoiceLine("Service", Money("-1.00", "USD"))
        with self.assertRaises(InvoiceValidationError):
            InvoiceLine("Discount", Money("1.00", "USD"), kind=InvoiceLineKind.DISCOUNT)
        with self.assertRaises(InvoiceValidationError):
            InvoiceLine("Credit", Money("1.00", "USD"), kind=InvoiceLineKind.CREDIT)

    def test_line_allows_zero_and_negative_discount_or_credit(self) -> None:
        self.assertEqual(
            InvoiceLine("Discount", Money("0.00", "USD"), kind=InvoiceLineKind.DISCOUNT).amount,
            Money.zero("USD"),
        )
        self.assertEqual(
            InvoiceLine("Credit", Money("-5.00", "USD"), kind=InvoiceLineKind.CREDIT).amount,
            Money("-5.00", "USD"),
        )

    def test_line_rejects_invalid_tax(self) -> None:
        with self.assertRaises(InvoiceValidationError):
            InvoiceLine("Service", Money("1.00", "USD"), tax=Money("-0.10", "USD"))
        with self.assertRaises(CurrencyMismatchError):
            InvoiceLine("Service", Money("1.00", "USD"), tax=Money("0.10", "EUR"))

    def test_line_rejects_invalid_unit_price(self) -> None:
        with self.assertRaises(InvoiceValidationError):
            InvoiceLine("Service", Money("1.00", "USD"), unit_price=Money("-1.00", "USD"))
        with self.assertRaises(CurrencyMismatchError):
            InvoiceLine("Service", Money("1.00", "USD"), unit_price=Money("1.00", "EUR"))

    def test_line_rejects_invalid_quantity(self) -> None:
        with self.assertRaises(InvoiceValidationError):
            InvoiceLine("Service", Money("1.00", "USD"), quantity="-1")
        with self.assertRaises(BillingValidationError):
            InvoiceLine("Service", Money("1.00", "USD"), quantity=1.5)  # type: ignore[arg-type]

    def test_line_rejects_invalid_kind(self) -> None:
        with self.assertRaises(InvoiceValidationError):
            InvoiceLine("Service", Money("1.00", "USD"), kind="refund")  # type: ignore[arg-type]

    def test_from_rating_line_charge_and_discount(self) -> None:
        charge = LineItem("Usage", Money("10.00", "USD"), LineKind.USAGE, quantity=Decimal("2"))
        discount = LineItem("Discount", Money("-1.00", "USD"), LineKind.DISCOUNT)
        converted_charge = InvoiceLine.from_rating_line(charge)
        converted_discount = InvoiceLine.from_rating_line(discount)
        self.assertEqual(converted_charge.kind, InvoiceLineKind.CHARGE)
        self.assertEqual(converted_charge.quantity, Decimal("2"))
        self.assertEqual(converted_discount.kind, InvoiceLineKind.DISCOUNT)

    def test_from_rating_line_rejects_invalid_input(self) -> None:
        with self.assertRaises(InvoiceValidationError):
            InvoiceLine.from_rating_line("line")  # type: ignore[arg-type]

    def test_line_to_dict(self) -> None:
        payload = InvoiceLine("Service", Money("10.00", "USD"), tax=Money("1.00", "USD")).to_dict()
        self.assertEqual(payload["description"], "Service")
        self.assertEqual(payload["amount"]["amount"], "10.00")
        self.assertEqual(payload["tax"]["amount"], "1.00")
        self.assertEqual(payload["quantity"], "1")
        self.assertEqual(payload["kind"], "charge")


class PaymentTests(unittest.TestCase):
    def test_payment_valid_defaults_and_naive_datetime_normalized(self) -> None:
        payment = Payment("pay-1", Money("10.00", "USD"), datetime(2026, 1, 2, 3, 4, 5))
        self.assertEqual(payment.method, "manual")
        self.assertIsNone(payment.reference)
        self.assertEqual(payment.paid_at.tzinfo, UTC)

    def test_payment_rejects_invalid_id_amount_and_fields(self) -> None:
        cases = (
            {"payment_id": ""},
            {"payment_id": "bad id"},
            {"amount": Money("0.00", "USD")},
            {"amount": Money("-1.00", "USD")},
            {"amount": "10.00"},
            {"method": ""},
            {"method": "x" * 65},
            {"reference": "x" * 257},
            {"reference": 123},
        )
        for overrides in cases:
            payload = {"payment_id": "pay-1", "amount": Money("10.00", "USD"), "paid_at": datetime(2026, 1, 1, tzinfo=UTC)}
            payload.update(overrides)
            with self.subTest(overrides=overrides):
                with self.assertRaises((InvoicePaymentError, BillingValidationError)):
                    Payment(**payload)  # type: ignore[arg-type]

    def test_payment_to_dict(self) -> None:
        payment = Payment(
            "pay-1",
            Money("10.00", "USD"),
            datetime(2026, 1, 1, tzinfo=UTC),
            method="card",
            reference="txn-1",
        )
        payload = payment.to_dict()
        self.assertEqual(payload["payment_id"], "pay-1")
        self.assertEqual(payload["method"], "card")
        self.assertEqual(payload["reference"], "txn-1")


class InvoiceNumberGeneratorTests(unittest.TestCase):
    def test_default_generator_format_and_sequence(self) -> None:
        generator = InvoiceNumberGenerator()
        self.assertEqual(generator.next(year=2026), "INV-2026-000001")
        self.assertEqual(generator.next(year=2026), "INV-2026-000002")
        self.assertEqual(generator.next_sequence, 3)

    def test_generator_without_year_and_custom_width(self) -> None:
        generator = InvoiceNumberGenerator("BILL", width=3, start=9, include_year=False)
        self.assertEqual(generator.next(), "BILL-009")
        self.assertEqual(generator.next(), "BILL-010")

    def test_generator_validation(self) -> None:
        for kwargs in (
            {"prefix": ""},
            {"prefix": "1INV"},
            {"prefix": "bad prefix"},
            {"prefix": "X" * 17},
            {"width": 0},
            {"width": 13},
            {"width": True},
            {"start": 0},
            {"start": True},
            {"include_year": "yes"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(BillingValidationError):
                    InvoiceNumberGenerator(**kwargs)  # type: ignore[arg-type]

    def test_generator_rejects_invalid_year(self) -> None:
        generator = InvoiceNumberGenerator()
        for year in (0, 10000, True, "2026"):
            with self.subTest(year=year):
                with self.assertRaises(BillingValidationError):
                    generator.next(year=year)  # type: ignore[arg-type]

    def test_default_generator_instance(self) -> None:
        self.assertIsInstance(DEFAULT_INVOICE_NUMBER_GENERATOR, InvoiceNumberGenerator)


class InvoiceConstructionTests(unittest.TestCase):
    def test_invoice_defaults_with_issue_date(self) -> None:
        invoice = Invoice("acct-1", issue_date=ISSUE)
        self.assertEqual(invoice.status, InvoiceStatus.DRAFT)
        self.assertEqual(invoice.issue_date, ISSUE)
        self.assertEqual(invoice.due_date, ISSUE + timedelta(days=30))
        self.assertTrue(invoice.number.startswith("INV-2026-"))
        self.assertEqual(invoice.invoice_id, invoice.number)
        self.assertEqual(invoice.lines, ())
        self.assertEqual(invoice.payments, ())

    def test_invoice_custom_number_and_id_and_generator(self) -> None:
        generator = InvoiceNumberGenerator("CUSTOM", width=4, include_year=False)
        first = Invoice("acct", issue_date=ISSUE, number_generator=generator)
        second = Invoice("acct", issue_date=ISSUE, number_generator=generator)
        self.assertEqual(first.number, "CUSTOM-0001")
        self.assertEqual(first.invoice_id, "CUSTOM-0001")
        self.assertEqual(second.number, "CUSTOM-0002")
        explicit = Invoice("acct", invoice_id="inv-9", number="INV-9", issue_date=ISSUE)
        self.assertEqual(explicit.invoice_id, "inv-9")
        self.assertEqual(explicit.number, "INV-9")

    def test_invoice_custom_due_days_and_due_date(self) -> None:
        self.assertEqual(Invoice("acct", issue_date=ISSUE, due_days=7).due_date, date(2026, 1, 8))
        self.assertEqual(
            Invoice("acct", issue_date=ISSUE, due_date=date(2026, 2, 15)).due_date,
            date(2026, 2, 15),
        )

    def test_invoice_normalizes_datetime_dates(self) -> None:
        invoice = Invoice(
            "acct",
            issue_date=datetime(2026, 1, 1, 23, 30, tzinfo=UTC),
            due_date=datetime(2026, 1, 31, 1, 0, tzinfo=UTC),
        )
        self.assertEqual(invoice.issue_date, date(2026, 1, 1))
        self.assertEqual(invoice.due_date, date(2026, 1, 31))

    def test_invoice_validation_errors(self) -> None:
        with self.assertRaises(BillingValidationError):
            Invoice("bad id", issue_date=ISSUE)
        with self.assertRaises(BillingValidationError):
            Invoice("acct", currency="ZZZ", issue_date=ISSUE)
        with self.assertRaises(InvoiceValidationError):
            Invoice("acct", issue_date=ISSUE, due_days=-1)
        with self.assertRaises(InvoiceValidationError):
            Invoice("acct", issue_date=ISSUE, due_date=date(2025, 12, 31))
        with self.assertRaises(BillingValidationError):
            Invoice("acct", issue_date=ISSUE, number="bad number")
        with self.assertRaises(InvoiceValidationError):
            Invoice("acct", issue_date=ISSUE, number_generator="gen")  # type: ignore[arg-type]

    def test_invoice_rejects_line_currency_mismatch_and_invalid_line(self) -> None:
        with self.assertRaises(CurrencyMismatchError):
            Invoice("acct", currency="USD", lines=(InvoiceLine("x", Money("1.00", "EUR")),))
        with self.assertRaises(InvoiceValidationError):
            Invoice("acct", lines=("bad",))  # type: ignore[arg-type]

    def test_invoice_issue_date_non_date_rejected(self) -> None:
        with self.assertRaises(BillingValidationError):
            Invoice("acct", issue_date="2026-01-01")  # type: ignore[arg-type]


class InvoiceLineManagementTests(unittest.TestCase):
    def test_add_line_on_draft_updates_totals(self) -> None:
        invoice = Invoice("acct", issue_date=ISSUE)
        invoice.add_line(InvoiceLine("A", Money("10.00", "USD")))
        invoice.add_line(InvoiceLine("B", Money("5.00", "USD"), tax=Money("0.50", "USD")))
        self.assertEqual(invoice.subtotal, Money("15.00", "USD"))
        self.assertEqual(invoice.tax_total, Money("0.50", "USD"))
        self.assertEqual(invoice.total, Money("15.50", "USD"))
        self.assertEqual(len(invoice.lines), 2)

    def test_add_line_after_open_raises_state_error(self) -> None:
        invoice = make_invoice().open()
        with self.assertRaises(InvalidInvoiceStateError):
            invoice.add_line(InvoiceLine("Late", Money("1.00", "USD")))

    def test_add_line_rejects_currency_mismatch(self) -> None:
        invoice = Invoice("acct", currency="USD", issue_date=ISSUE)
        with self.assertRaises(CurrencyMismatchError):
            invoice.add_line(InvoiceLine("EUR", Money("1.00", "EUR")))

    def test_open_empty_invoice_rejected(self) -> None:
        with self.assertRaises(InvoiceValidationError):
            Invoice("acct", issue_date=ISSUE).open()

    def test_open_negative_total_rejected(self) -> None:
        invoice = Invoice(
            "acct",
            issue_date=ISSUE,
            lines=(InvoiceLine("Credit", Money("-5.00", "USD"), kind=InvoiceLineKind.CREDIT),),
        )
        with self.assertRaises(InvoiceValidationError):
            invoice.open()

    def test_open_transitions_draft_to_open(self) -> None:
        invoice = make_invoice()
        self.assertTrue(invoice.can_transition(InvoiceStatus.OPEN))
        self.assertIs(invoice.open(), invoice)
        self.assertEqual(invoice.status, InvoiceStatus.OPEN)
        self.assertEqual(invoice.balance, Money("108.25", "USD"))

    def test_open_twice_raises_transition_error(self) -> None:
        invoice = make_invoice().open()
        with self.assertRaises(InvalidInvoiceTransitionError) as captured:
            invoice.open()
        self.assertEqual(captured.exception.current_status, "open")
        self.assertEqual(captured.exception.target_status, "open")

    def test_void_draft_invoice(self) -> None:
        invoice = Invoice("acct", issue_date=ISSUE)
        self.assertIs(invoice.void("duplicate"), invoice)
        self.assertEqual(invoice.status, InvoiceStatus.VOID)
        self.assertEqual(invoice.void_reason, "duplicate")
        self.assertIsNotNone(invoice.voided_at)
        self.assertEqual(invoice.balance, Money.zero("USD"))

    def test_void_open_invoice_and_balance_zero(self) -> None:
        invoice = make_invoice().open()
        invoice.void()
        self.assertEqual(invoice.status, InvoiceStatus.VOID)
        self.assertEqual(invoice.total, Money("108.25", "USD"))
        self.assertEqual(invoice.balance, Money.zero("USD"))

    def test_void_with_payments_rejected(self) -> None:
        invoice = make_invoice().open()
        invoice.pay(Money("10.00", "USD"))
        with self.assertRaises(InvalidInvoiceTransitionError) as captured:
            invoice.void()
        self.assertEqual(captured.exception.reason, "invoice has recorded payments")

    def test_void_terminal_states_rejected(self) -> None:
        paid = make_invoice().open()
        paid.pay(Money("108.25", "USD"))
        with self.assertRaises(InvalidInvoiceTransitionError):
            paid.void()
        voided = make_invoice().void()
        with self.assertRaises(InvalidInvoiceTransitionError):
            voided.void()
        uncollectible = make_invoice().open().mark_uncollectible()
        with self.assertRaises(InvalidInvoiceTransitionError):
            uncollectible.void()

    def test_void_reason_validation(self) -> None:
        with self.assertRaises(InvoiceValidationError):
            make_invoice().void("x" * 257)
        with self.assertRaises(InvoiceValidationError):
            make_invoice().void(123)  # type: ignore[arg-type]

    def test_mark_uncollectible_and_reopen(self) -> None:
        invoice = make_invoice().open()
        invoice.mark_uncollectible("customer bankrupt")
        self.assertEqual(invoice.status, InvoiceStatus.UNCOLLECTIBLE)
        self.assertEqual(invoice.uncollectible_reason, "customer bankrupt")
        self.assertIs(invoice.reopen(), invoice)
        self.assertEqual(invoice.status, InvoiceStatus.OPEN)
        self.assertIsNone(invoice.uncollectible_reason)

    def test_mark_uncollectible_only_from_open(self) -> None:
        with self.assertRaises(InvalidInvoiceTransitionError):
            make_invoice().mark_uncollectible()
        paid = make_invoice().open()
        paid.pay(Money("108.25", "USD"))
        with self.assertRaises(InvalidInvoiceTransitionError):
            paid.mark_uncollectible()

    def test_reopen_only_from_uncollectible(self) -> None:
        with self.assertRaises(InvalidInvoiceTransitionError):
            make_invoice().open().reopen()

    def test_can_transition_and_allowed_map(self) -> None:
        draft = make_invoice()
        self.assertFalse(draft.can_transition(InvoiceStatus.PAID))
        self.assertTrue(draft.can_transition("void"))
        self.assertEqual(ALLOWED_TRANSITIONS[InvoiceStatus.PAID], frozenset())
        with self.assertRaises(BillingValidationError):
            draft.can_transition("unknown")

    def test_invoice_to_dict(self) -> None:
        invoice = make_invoice().open()
        invoice.pay(Money("8.25", "USD"))
        payload = invoice.to_dict()
        self.assertEqual(payload["invoice_id"], "INV-TEST-1")
        self.assertEqual(payload["status"], "open")
        self.assertEqual(payload["total"]["amount"], "108.25")
        self.assertEqual(payload["amount_paid"]["amount"], "8.25")
        self.assertEqual(payload["balance"]["amount"], "100.00")
        self.assertEqual(len(payload["lines"]), 1)
        self.assertEqual(len(payload["payments"]), 1)


class InvoicePaymentTests(unittest.TestCase):
    def test_pay_draft_rejected(self) -> None:
        with self.assertRaises(InvalidInvoiceStateError):
            make_invoice().pay(Money("1.00", "USD"))

    def test_partial_payment_keeps_invoice_open(self) -> None:
        invoice = make_invoice().open()
        payment = invoice.pay(Money("50.00", "USD"))
        self.assertIsInstance(payment, Payment)
        self.assertEqual(payment.amount, Money("50.00", "USD"))
        self.assertEqual(invoice.status, InvoiceStatus.OPEN)
        self.assertEqual(invoice.amount_paid, Money("50.00", "USD"))
        self.assertEqual(invoice.balance, Money("58.25", "USD"))
        self.assertEqual(invoice.balance_due, Money("58.25", "USD"))
        self.assertIsNone(invoice.paid_at)

    def test_full_payment_marks_paid(self) -> None:
        invoice = make_invoice().open()
        paid_at = datetime(2026, 1, 15, 9, 30, tzinfo=UTC)
        payment = invoice.pay(Money("108.25", "USD"), paid_at=paid_at)
        self.assertEqual(invoice.status, InvoiceStatus.PAID)
        self.assertEqual(invoice.balance, Money.zero("USD"))
        self.assertEqual(invoice.paid_at, paid_at)
        self.assertEqual(payment.paid_at, paid_at)
        self.assertEqual(payment.payment_id, "PAY-INV-TEST-1-001")

    def test_multiple_partial_payments_then_final(self) -> None:
        invoice = make_invoice().open()
        first = invoice.pay(Money("40.00", "USD"))
        second = invoice.pay(Money("60.00", "USD"))
        third = invoice.pay(Money("8.25", "USD"))
        self.assertEqual(
            [p.payment_id for p in (first, second, third)],
            ["PAY-INV-TEST-1-001", "PAY-INV-TEST-1-002", "PAY-INV-TEST-1-003"],
        )
        self.assertEqual(invoice.status, InvoiceStatus.PAID)
        self.assertEqual(invoice.balance, Money.zero("USD"))
        self.assertEqual(len(invoice.payments), 3)

    def test_overpayment_rejected_without_mutation(self) -> None:
        invoice = make_invoice().open()
        with self.assertRaises(OverpaymentError) as captured:
            invoice.pay(Money("108.26", "USD"))
        self.assertEqual(captured.exception.invoice_id, "INV-TEST-1")
        self.assertEqual(captured.exception.details["balance"], "108.25")
        self.assertEqual(invoice.payments, ())
        self.assertEqual(invoice.status, InvoiceStatus.OPEN)

    def test_pay_invalid_amount_and_currency(self) -> None:
        invoice = make_invoice().open()
        with self.assertRaises(InvoicePaymentError):
            invoice.pay(Money("0.00", "USD"))
        with self.assertRaises(InvoicePaymentError):
            invoice.pay(Money("-1.00", "USD"))
        with self.assertRaises(InvoicePaymentError):
            invoice.pay("10.00")  # type: ignore[arg-type]
        with self.assertRaises(CurrencyMismatchError):
            invoice.pay(Money("10.00", "EUR"))

    def test_pay_duplicate_payment_id_rejected(self) -> None:
        invoice = make_invoice().open()
        invoice.pay(Money("10.00", "USD"), payment_id="pay-1")
        with self.assertRaises(InvoicePaymentError):
            invoice.pay(Money("10.00", "USD"), payment_id="pay-1")

    def test_pay_custom_metadata_and_naive_paid_at(self) -> None:
        invoice = make_invoice().open()
        payment = invoice.pay(
            Money("10.00", "USD"),
            paid_at=datetime(2026, 1, 10, 12, 0),
            method="bank_transfer",
            reference="REF-9",
            payment_id="pay-custom",
        )
        self.assertEqual(payment.payment_id, "pay-custom")
        self.assertEqual(payment.method, "bank_transfer")
        self.assertEqual(payment.reference, "REF-9")
        self.assertEqual(payment.paid_at.tzinfo, UTC)

    def test_pay_after_paid_void_or_uncollectible_rejected(self) -> None:
        paid = make_invoice().open()
        paid.pay(Money("108.25", "USD"))
        with self.assertRaises(InvalidInvoiceStateError):
            paid.pay(Money("1.00", "USD"))
        voided = make_invoice().open().void()
        with self.assertRaises(InvalidInvoiceStateError):
            voided.pay(Money("1.00", "USD"))
        uncollectible = make_invoice().open().mark_uncollectible()
        with self.assertRaises(InvalidInvoiceStateError):
            uncollectible.pay(Money("1.00", "USD"))

    def test_pay_after_reopen_works(self) -> None:
        invoice = make_invoice().open().mark_uncollectible()
        invoice.reopen()
        invoice.pay(Money("108.25", "USD"))
        self.assertEqual(invoice.status, InvoiceStatus.PAID)

    def test_zero_total_open_invoice_rejects_any_payment(self) -> None:
        invoice = Invoice(
            "acct",
            issue_date=ISSUE,
            lines=(InvoiceLine("Free", Money("0.00", "USD")),),
        ).open()
        self.assertEqual(invoice.balance, Money.zero("USD"))
        with self.assertRaises(OverpaymentError):
            invoice.pay(Money("0.01", "USD"))


class InvoiceOverdueTests(unittest.TestCase):
    def test_not_overdue_before_due_date(self) -> None:
        invoice = make_invoice().open()
        self.assertFalse(invoice.is_overdue(date(2026, 1, 30)))
        self.assertEqual(invoice.days_overdue(date(2026, 1, 30)), 0)

    def test_not_overdue_on_due_date(self) -> None:
        invoice = make_invoice().open()
        self.assertFalse(invoice.is_overdue(DUE))

    def test_overdue_after_due_date(self) -> None:
        invoice = make_invoice().open()
        self.assertTrue(invoice.is_overdue(date(2026, 2, 1)))
        self.assertEqual(invoice.days_overdue(date(2026, 2, 1)), 1)
        self.assertEqual(invoice.days_overdue(date(2026, 2, 10)), 10)

    def test_partial_payment_remains_overdue(self) -> None:
        invoice = make_invoice().open()
        invoice.pay(Money("100.00", "USD"))
        self.assertTrue(invoice.is_overdue(date(2026, 2, 1)))

    def test_paid_void_uncollectible_draft_not_overdue(self) -> None:
        draft = make_invoice()
        self.assertFalse(draft.is_overdue(date(2026, 3, 1)))
        paid = make_invoice().open()
        paid.pay(Money("108.25", "USD"))
        self.assertFalse(paid.is_overdue(date(2026, 3, 1)))
        voided = make_invoice().open().void()
        self.assertFalse(voided.is_overdue(date(2026, 3, 1)))
        uncollectible = make_invoice().open().mark_uncollectible()
        self.assertFalse(uncollectible.is_overdue(date(2026, 3, 1)))

    def test_days_overdue_zero_when_not_overdue(self) -> None:
        invoice = make_invoice().open()
        self.assertEqual(invoice.days_overdue(DUE), 0)
        self.assertEqual(invoice.days_overdue(date(2025, 12, 1)), 0)

    def test_is_overdue_accepts_datetime(self) -> None:
        invoice = make_invoice().open()
        self.assertTrue(invoice.is_overdue(datetime(2026, 2, 1, 0, 1, tzinfo=UTC)))
        self.assertFalse(invoice.is_overdue(datetime(2026, 1, 31, 23, 59, tzinfo=UTC)))

    def test_overdue_default_uses_current_date(self) -> None:
        old = Invoice(
            "acct",
            issue_date=date(2000, 1, 1),
            due_days=1,
            lines=(InvoiceLine("Old", Money("1.00", "USD")),),
        ).open()
        self.assertTrue(old.is_overdue())
        future = Invoice(
            "acct",
            issue_date=date(2099, 1, 1),
            due_days=30,
            lines=(InvoiceLine("Future", Money("1.00", "USD")),),
        ).open()
        self.assertFalse(future.is_overdue())


class InvoiceFromRatingTests(unittest.TestCase):
    def _result(self, *, tax: bool = True) -> object:
        plan = PricingPlan.tiered(
            "pro",
            "Pro",
            (PricingTier("100", "0.10"), PricingTier(None, "0.05")),
            fixed_fee="29.00",
        )
        records = (UsageRecord("r1", "acct-1", "requests", Decimal("100"), datetime(2026, 1, 1, tzinfo=UTC)),)
        return RatingEngine().rate(
            plan,
            records,
            discounts=(PercentageDiscount("10"), FixedDiscount(Money("5.00", "USD"))),
            tax=Tax("8.25", "Sales") if tax else None,
        )

    def test_from_rating_creates_matching_totals(self) -> None:
        result = self._result()
        invoice = Invoice.from_rating(
            result,  # type: ignore[arg-type]
            issue_date=ISSUE,
            due_date=DUE,
            number="INV-RATED-1",
        )
        self.assertEqual(invoice.account_id, "acct-1")
        self.assertEqual(invoice.subtotal, result.discounted_subtotal)  # type: ignore[attr-defined]
        self.assertEqual(invoice.tax_total, result.tax_total)  # type: ignore[attr-defined]
        self.assertEqual(invoice.total, result.total)  # type: ignore[attr-defined]
        self.assertEqual(invoice.status, InvoiceStatus.DRAFT)
        self.assertEqual(len(invoice.lines), len(result.lines) + 1)  # type: ignore[attr-defined]

    def test_from_rating_without_tax_has_no_tax_line(self) -> None:
        result = self._result(tax=False)
        invoice = Invoice.from_rating(
            result,  # type: ignore[arg-type]
            issue_date=ISSUE,
            number="INV-RATED-2",
        )
        self.assertEqual(invoice.tax_total, Money.zero("USD"))
        self.assertEqual(invoice.total, result.total)  # type: ignore[attr-defined]

    def test_from_rating_inclusive_tax_rejected(self) -> None:
        plan = PricingPlan.per_unit("pro", "Pro", "0.10")
        result = RatingEngine().rate(
            plan,
            (UsageRecord("r1", "acct", "requests", Decimal("10"), datetime(2026, 1, 1, tzinfo=UTC)),),
            tax=Tax("10"),
            tax_inclusive=True,
        )
        with self.assertRaises(InvoiceValidationError):
            Invoice.from_rating(result)

    def test_from_rating_requires_account(self) -> None:
        plan = PricingPlan.per_unit("pro", "Pro", "0.10")
        result = RatingEngine().rate(plan, ())
        with self.assertRaises(InvoiceValidationError):
            Invoice.from_rating(result)
        invoice = Invoice.from_rating(result, account_id="acct-explicit", number="INV-X")
        self.assertEqual(invoice.account_id, "acct-explicit")

    def test_from_rating_rejects_invalid_result(self) -> None:
        with self.assertRaises(InvoiceValidationError):
            Invoice.from_rating("result")  # type: ignore[arg-type]

    def test_from_rating_custom_generator(self) -> None:
        result = self._result(tax=False)
        generator = InvoiceNumberGenerator("RATED", width=2, include_year=False)
        invoice = Invoice.from_rating(
            result,  # type: ignore[arg-type]
            issue_date=ISSUE,
            number_generator=generator,
        )
        self.assertEqual(invoice.number, "RATED-01")


if __name__ == "__main__":
    unittest.main()
