"""Invoices, line items, payments, status transitions, and numbering."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from threading import RLock
from types import MappingProxyType
from typing import Any

from .errors import (
    BillingValidationError,
    CurrencyMismatchError,
    InvalidInvoiceStateError,
    InvalidInvoiceTransitionError,
    InvoicePaymentError,
    InvoiceValidationError,
    OverpaymentError,
    ensure_utc,
    utc_now,
    validate_identifier,
)
from .money import Currency, Money, ensure_decimal, resolve_currency
from .rating import LineItem, LineKind, RatingResult

_PREFIX_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


class InvoiceStatus(StrEnum):
    """Invoice lifecycle states."""

    DRAFT = "draft"
    OPEN = "open"
    PAID = "paid"
    VOID = "void"
    UNCOLLECTIBLE = "uncollectible"


class InvoiceLineKind(StrEnum):
    """Kinds of invoice lines."""

    CHARGE = "charge"
    DISCOUNT = "discount"
    CREDIT = "credit"


ALLOWED_TRANSITIONS: Mapping[InvoiceStatus, frozenset[InvoiceStatus]] = MappingProxyType(
    {
        InvoiceStatus.DRAFT: frozenset({InvoiceStatus.OPEN, InvoiceStatus.VOID}),
        InvoiceStatus.OPEN: frozenset(
            {InvoiceStatus.PAID, InvoiceStatus.VOID, InvoiceStatus.UNCOLLECTIBLE}
        ),
        InvoiceStatus.PAID: frozenset(),
        InvoiceStatus.VOID: frozenset(),
        InvoiceStatus.UNCOLLECTIBLE: frozenset({InvoiceStatus.OPEN}),
    }
)


def _coerce_date(value: date | datetime, *, field_name: str) -> date:
    if isinstance(value, datetime):
        return ensure_utc(value, field_name=field_name).date()
    if isinstance(value, date):
        return value
    raise BillingValidationError(
        f"{field_name} must be a date or datetime",
        details={"field": field_name, "value_type": type(value).__name__},
    )


def _coerce_status(value: InvoiceStatus | str) -> InvoiceStatus:
    if isinstance(value, InvoiceStatus):
        return value
    if not isinstance(value, str):
        raise BillingValidationError("invoice status must be an InvoiceStatus or string")
    try:
        return InvoiceStatus(value)
    except (ValueError, TypeError):
        raise BillingValidationError(
            "invoice status is not supported",
            details={"allowed": [member.value for member in InvoiceStatus]},
        ) from None


@dataclass(frozen=True, slots=True)
class InvoiceLine:
    """One invoice line with an optional tax component."""

    description: str
    amount: Money
    tax: Money | None = None
    quantity: Decimal = Decimal("1")
    unit_price: Money | None = None
    kind: InvoiceLineKind = InvoiceLineKind.CHARGE

    def __post_init__(self) -> None:
        if not isinstance(self.description, str) or not self.description.strip():
            raise InvoiceValidationError("line description must be a non-empty string")
        if not isinstance(self.amount, Money):
            raise InvoiceValidationError("line amount must be Money")
        if not isinstance(self.kind, InvoiceLineKind):
            try:
                kind = InvoiceLineKind(self.kind)
            except (ValueError, TypeError):
                raise InvoiceValidationError(
                    "line kind is not supported",
                    details={"allowed": [member.value for member in InvoiceLineKind]},
                ) from None
            object.__setattr__(self, "kind", kind)
        quantity = ensure_decimal(self.quantity, field_name="quantity")
        if quantity < 0:
            raise InvoiceValidationError("line quantity must be non-negative")
        object.__setattr__(self, "quantity", quantity)
        if self.unit_price is not None:
            if not isinstance(self.unit_price, Money) or self.unit_price.is_negative:
                raise InvoiceValidationError("unit_price must be a non-negative Money")
            if self.unit_price.currency != self.amount.currency:
                raise CurrencyMismatchError(
                    expected=self.amount.currency.code,
                    actual=self.unit_price.currency.code,
                    operation="invoice line unit price",
                )
        if self.tax is not None:
            if not isinstance(self.tax, Money) or self.tax.is_negative:
                raise InvoiceValidationError("tax must be a non-negative Money")
            if self.tax.currency != self.amount.currency:
                raise CurrencyMismatchError(
                    expected=self.amount.currency.code,
                    actual=self.tax.currency.code,
                    operation="invoice line tax",
                )
        if self.kind in (InvoiceLineKind.DISCOUNT, InvoiceLineKind.CREDIT) and self.amount.is_positive:
            raise InvoiceValidationError("discount and credit lines must have non-positive amounts")
        if self.kind is InvoiceLineKind.CHARGE and self.amount.is_negative:
            raise InvoiceValidationError("charge lines must have non-negative amounts")

    @property
    def tax_amount(self) -> Money:
        return self.tax if self.tax is not None else Money.zero(self.amount.currency)

    @property
    def total(self) -> Money:
        return self.amount + self.tax_amount

    @classmethod
    def from_rating_line(cls, line: LineItem) -> InvoiceLine:
        """Convert a rating line into an invoice line."""

        if not isinstance(line, LineItem):
            raise InvoiceValidationError("line must be a rating LineItem")
        kind = InvoiceLineKind.DISCOUNT if line.kind is LineKind.DISCOUNT else InvoiceLineKind.CHARGE
        return cls(
            description=line.description,
            amount=line.amount,
            quantity=line.quantity if line.quantity is not None else Decimal("1"),
            kind=kind,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "description": self.description,
            "amount": self.amount.to_dict(),
            "tax": self.tax_amount.to_dict(),
            "quantity": format(self.quantity, "f"),
            "kind": self.kind.value,
        }


@dataclass(frozen=True, slots=True)
class Payment:
    """An immutable payment applied to an invoice."""

    payment_id: str
    amount: Money
    paid_at: datetime
    method: str = "manual"
    reference: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.payment_id, field_name="payment_id")
        if not isinstance(self.amount, Money) or not self.amount.is_positive:
            raise InvoicePaymentError("payment amount must be a positive Money")
        if not isinstance(self.method, str) or not self.method.strip() or len(self.method) > 64:
            raise InvoicePaymentError("payment method must be a non-empty string of at most 64 characters")
        if self.reference is not None:
            if not isinstance(self.reference, str) or len(self.reference) > 256:
                raise InvoicePaymentError("payment reference must be a string of at most 256 characters")
        object.__setattr__(self, "paid_at", ensure_utc(self.paid_at, field_name="paid_at"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "payment_id": self.payment_id,
            "amount": self.amount.to_dict(),
            "paid_at": self.paid_at.isoformat(),
            "method": self.method,
            "reference": self.reference,
        }


class InvoiceNumberGenerator:
    """Thread-safe sequential invoice number generator."""

    def __init__(
        self,
        prefix: str = "INV",
        *,
        width: int = 6,
        start: int = 1,
        include_year: bool = True,
    ) -> None:
        if not isinstance(prefix, str) or len(prefix) > 16 or _PREFIX_PATTERN.fullmatch(prefix) is None:
            raise BillingValidationError(
                "prefix must start with a letter and contain only letters, digits, '_' or '-'",
                details={"field": "prefix"},
            )
        if isinstance(width, bool) or not isinstance(width, int) or not 1 <= width <= 12:
            raise BillingValidationError("width must be an integer between 1 and 12")
        if isinstance(start, bool) or not isinstance(start, int) or start < 1:
            raise BillingValidationError("start must be a positive integer")
        if not isinstance(include_year, bool):
            raise BillingValidationError("include_year must be a boolean")
        self._prefix = prefix
        self._width = width
        self._include_year = include_year
        self._next = start
        self._lock = RLock()

    @property
    def next_sequence(self) -> int:
        with self._lock:
            return self._next

    def next(self, *, year: int | None = None) -> str:
        """Generate and consume the next invoice number."""

        if self._include_year:
            if year is None:
                year = utc_now().year
            if isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 9999:
                raise BillingValidationError("year must be an integer between 1 and 9999")
        with self._lock:
            sequence = self._next
            self._next += 1
        if self._include_year:
            return f"{self._prefix}-{year:04d}-{sequence:0{self._width}d}"
        return f"{self._prefix}-{sequence:0{self._width}d}"


DEFAULT_INVOICE_NUMBER_GENERATOR = InvoiceNumberGenerator()


class Invoice:
    """A mutable invoice aggregate with explicit lifecycle transitions."""

    __slots__ = (
        "_account_id",
        "_currency",
        "_due_date",
        "_invoice_id",
        "_issue_date",
        "_lines",
        "_number",
        "_paid_at",
        "_payments",
        "_status",
        "_uncollectible_reason",
        "_void_reason",
        "_voided_at",
    )

    def __init__(
        self,
        account_id: str,
        *,
        invoice_id: str | None = None,
        currency: Currency | str = "USD",
        lines: Iterable[InvoiceLine] = (),
        issue_date: date | datetime | None = None,
        due_date: date | datetime | None = None,
        due_days: int = 30,
        number: str | None = None,
        number_generator: InvoiceNumberGenerator | None = None,
    ) -> None:
        validate_identifier(account_id, field_name="account_id")
        resolved_currency = resolve_currency(currency)
        issued = _coerce_date(issue_date, field_name="issue_date") if issue_date is not None else utc_now().date()
        if isinstance(due_days, bool) or not isinstance(due_days, int) or due_days < 0:
            raise InvoiceValidationError("due_days must be a non-negative integer")
        if due_date is not None:
            due = _coerce_date(due_date, field_name="due_date")
            if due < issued:
                raise InvoiceValidationError(
                    "due_date must not precede issue_date",
                    details={"issue_date": issued.isoformat(), "due_date": due.isoformat()},
                )
        else:
            due = issued + timedelta(days=due_days)
        if number is not None:
            resolved_number = validate_identifier(number, field_name="number", max_length=64)
        else:
            generator = number_generator if number_generator is not None else DEFAULT_INVOICE_NUMBER_GENERATOR
            if not isinstance(generator, InvoiceNumberGenerator):
                raise InvoiceValidationError("number_generator must be an InvoiceNumberGenerator")
            resolved_number = generator.next(year=issued.year)
        resolved_id = resolved_number if invoice_id is None else validate_identifier(invoice_id, field_name="invoice_id")
        self._account_id = account_id
        self._invoice_id = resolved_id
        self._number = resolved_number
        self._currency = resolved_currency
        self._issue_date = issued
        self._due_date = due
        self._status = InvoiceStatus.DRAFT
        self._lines: list[InvoiceLine] = []
        self._payments: list[Payment] = []
        self._paid_at: datetime | None = None
        self._voided_at: datetime | None = None
        self._void_reason: str | None = None
        self._uncollectible_reason: str | None = None
        for line in lines:
            self.add_line(line)

    @property
    def invoice_id(self) -> str:
        return self._invoice_id

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def number(self) -> str:
        return self._number

    @property
    def currency(self) -> Currency:
        return self._currency

    @property
    def issue_date(self) -> date:
        return self._issue_date

    @property
    def due_date(self) -> date:
        return self._due_date

    @property
    def status(self) -> InvoiceStatus:
        return self._status

    @property
    def lines(self) -> tuple[InvoiceLine, ...]:
        return tuple(self._lines)

    @property
    def payments(self) -> tuple[Payment, ...]:
        return tuple(self._payments)

    @property
    def paid_at(self) -> datetime | None:
        return self._paid_at

    @property
    def voided_at(self) -> datetime | None:
        return self._voided_at

    @property
    def void_reason(self) -> str | None:
        return self._void_reason

    @property
    def uncollectible_reason(self) -> str | None:
        return self._uncollectible_reason

    @property
    def subtotal(self) -> Money:
        return Money.total((line.amount for line in self._lines), currency=self._currency)

    @property
    def tax_total(self) -> Money:
        return Money.total((line.tax_amount for line in self._lines), currency=self._currency)

    @property
    def total(self) -> Money:
        return self.subtotal + self.tax_total

    @property
    def amount_paid(self) -> Money:
        return Money.total((payment.amount for payment in self._payments), currency=self._currency)

    @property
    def balance(self) -> Money:
        if self._status is InvoiceStatus.VOID:
            return Money.zero(self._currency)
        return self.total - self.amount_paid

    @property
    def balance_due(self) -> Money:
        return self.balance

    def can_transition(self, target: InvoiceStatus | str) -> bool:
        target_status = _coerce_status(target)
        return target_status in ALLOWED_TRANSITIONS[self._status]

    def add_line(self, line: InvoiceLine) -> Invoice:
        if self._status is not InvoiceStatus.DRAFT:
            raise InvalidInvoiceStateError(
                invoice_id=self._invoice_id,
                status=self._status.value,
                operation="add line to",
            )
        if not isinstance(line, InvoiceLine):
            raise InvoiceValidationError("line must be an InvoiceLine")
        if line.amount.currency != self._currency:
            raise CurrencyMismatchError(
                expected=self._currency.code,
                actual=line.amount.currency.code,
                operation="invoice line",
            )
        self._lines.append(line)
        return self

    def open(self) -> Invoice:
        """Transition from draft to open."""

        if self._status is not InvoiceStatus.DRAFT:
            raise InvalidInvoiceTransitionError(
                invoice_id=self._invoice_id,
                current_status=self._status.value,
                target_status=InvoiceStatus.OPEN.value,
            )
        if not self._lines:
            raise InvoiceValidationError("cannot open an invoice without lines")
        if self.total.is_negative:
            raise InvoiceValidationError("cannot open an invoice with a negative total")
        self._status = InvoiceStatus.OPEN
        return self

    def void(self, reason: str | None = None) -> Invoice:
        """Void a draft or unpaid open invoice."""

        if self._status not in (InvoiceStatus.DRAFT, InvoiceStatus.OPEN):
            raise InvalidInvoiceTransitionError(
                invoice_id=self._invoice_id,
                current_status=self._status.value,
                target_status=InvoiceStatus.VOID.value,
            )
        if self._payments:
            raise InvalidInvoiceTransitionError(
                invoice_id=self._invoice_id,
                current_status=self._status.value,
                target_status=InvoiceStatus.VOID.value,
                reason="invoice has recorded payments",
            )
        if reason is not None and (not isinstance(reason, str) or len(reason) > 256):
            raise InvoiceValidationError("void reason must be a string of at most 256 characters")
        self._status = InvoiceStatus.VOID
        self._voided_at = utc_now()
        self._void_reason = reason
        return self

    def mark_uncollectible(self, reason: str | None = None) -> Invoice:
        """Write off an open invoice as uncollectible."""

        if self._status is not InvoiceStatus.OPEN:
            raise InvalidInvoiceTransitionError(
                invoice_id=self._invoice_id,
                current_status=self._status.value,
                target_status=InvoiceStatus.UNCOLLECTIBLE.value,
            )
        if reason is not None and (not isinstance(reason, str) or len(reason) > 256):
            raise InvoiceValidationError("reason must be a string of at most 256 characters")
        self._status = InvoiceStatus.UNCOLLECTIBLE
        self._uncollectible_reason = reason
        return self

    def reopen(self) -> Invoice:
        """Reopen an uncollectible invoice."""

        if self._status is not InvoiceStatus.UNCOLLECTIBLE:
            raise InvalidInvoiceTransitionError(
                invoice_id=self._invoice_id,
                current_status=self._status.value,
                target_status=InvoiceStatus.OPEN.value,
            )
        self._status = InvoiceStatus.OPEN
        self._uncollectible_reason = None
        return self

    def pay(
        self,
        amount: Money,
        *,
        paid_at: datetime | None = None,
        method: str = "manual",
        reference: str | None = None,
        payment_id: str | None = None,
    ) -> Payment:
        """Record a full or partial payment against an open invoice."""

        if self._status is not InvoiceStatus.OPEN:
            raise InvalidInvoiceStateError(
                invoice_id=self._invoice_id,
                status=self._status.value,
                operation="record payment on",
            )
        if not isinstance(amount, Money) or not amount.is_positive:
            raise InvoicePaymentError("payment amount must be a positive Money")
        if amount.currency != self._currency:
            raise CurrencyMismatchError(
                expected=self._currency.code,
                actual=amount.currency.code,
                operation="invoice payment",
            )
        outstanding = self.balance
        if amount > outstanding:
            raise OverpaymentError(
                invoice_id=self._invoice_id,
                attempted=format(amount.amount, "f"),
                balance=format(outstanding.amount, "f"),
            )
        timestamp = ensure_utc(paid_at, field_name="paid_at") if paid_at is not None else utc_now()
        resolved_id = (
            f"PAY-{self._number}-{len(self._payments) + 1:03d}"
            if payment_id is None
            else validate_identifier(payment_id, field_name="payment_id")
        )
        if any(payment.payment_id == resolved_id for payment in self._payments):
            raise InvoicePaymentError(
                "duplicate payment_id on invoice",
                details={"invoice_id": self._invoice_id, "payment_id": resolved_id},
            )
        payment = Payment(
            payment_id=resolved_id,
            amount=amount,
            paid_at=timestamp,
            method=method,
            reference=reference,
        )
        self._payments.append(payment)
        if self.balance.is_zero:
            self._status = InvoiceStatus.PAID
            self._paid_at = timestamp
        return payment

    def is_overdue(self, as_of: date | datetime | None = None) -> bool:
        """Return whether an open invoice has a positive balance past its due date."""

        moment = _coerce_date(as_of, field_name="as_of") if as_of is not None else utc_now().date()
        return (
            self._status is InvoiceStatus.OPEN
            and self.balance.is_positive
            and moment > self._due_date
        )

    def days_overdue(self, as_of: date | datetime | None = None) -> int:
        """Return the number of days past due, or zero when not overdue."""

        if not self.is_overdue(as_of):
            return 0
        moment = _coerce_date(as_of, field_name="as_of") if as_of is not None else utc_now().date()
        return (moment - self._due_date).days

    @classmethod
    def from_rating(
        cls,
        result: RatingResult,
        *,
        account_id: str | None = None,
        invoice_id: str | None = None,
        issue_date: date | datetime | None = None,
        due_date: date | datetime | None = None,
        due_days: int = 30,
        number: str | None = None,
        number_generator: InvoiceNumberGenerator | None = None,
    ) -> Invoice:
        """Create a draft invoice from a tax-exclusive rating result."""

        if not isinstance(result, RatingResult):
            raise InvoiceValidationError("result must be a RatingResult")
        if result.tax_breakdown is not None and result.tax_breakdown.inclusive:
            raise InvoiceValidationError(
                "cannot create an invoice from a tax-inclusive rating result"
            )
        resolved_account = account_id if account_id is not None else result.account_id
        if resolved_account is None:
            raise InvoiceValidationError("account_id is required to create an invoice")
        lines = [InvoiceLine.from_rating_line(line) for line in result.lines]
        if result.tax_total.is_positive:
            breakdown = result.tax_breakdown
            description = (
                f"{breakdown.name} ({format(breakdown.rate, 'f')}%)"
                if breakdown is not None
                else "Tax"
            )
            lines.append(
                InvoiceLine(
                    description=description,
                    amount=Money.zero(result.currency),
                    tax=result.tax_total,
                )
            )
        return cls(
            resolved_account,
            invoice_id=invoice_id,
            currency=result.currency,
            lines=lines,
            issue_date=issue_date,
            due_date=due_date,
            due_days=due_days,
            number=number,
            number_generator=number_generator,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "invoice_id": self._invoice_id,
            "number": self._number,
            "account_id": self._account_id,
            "currency": self._currency.code,
            "status": self._status.value,
            "issue_date": self._issue_date.isoformat(),
            "due_date": self._due_date.isoformat(),
            "subtotal": self.subtotal.to_dict(),
            "tax_total": self.tax_total.to_dict(),
            "total": self.total.to_dict(),
            "amount_paid": self.amount_paid.to_dict(),
            "balance": self.balance.to_dict(),
            "lines": [line.to_dict() for line in self._lines],
            "payments": [payment.to_dict() for payment in self._payments],
        }


__all__ = [
    "ALLOWED_TRANSITIONS",
    "DEFAULT_INVOICE_NUMBER_GENERATOR",
    "Invoice",
    "InvoiceLine",
    "InvoiceLineKind",
    "InvoiceNumberGenerator",
    "InvoiceStatus",
    "Payment",
]
