"""Structured errors and shared input validators for FlowForge billing."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError

MAX_IDENTIFIER_LENGTH = 128
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]*$")
_CONTROL_CHARACTERS = frozenset(chr(code) for code in range(32)) | {"\x7f"}


def validate_identifier(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
) -> str:
    """Validate an opaque billing identifier without echoing its value."""

    if not isinstance(value, str) or not value.strip():
        raise BillingValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if len(value) > max_length:
        raise BillingValidationError(
            f"{field_name} must be at most {max_length} characters",
            details={"field": field_name, "length": len(value), "max_length": max_length},
        )
    if (
        any(character in _CONTROL_CHARACTERS for character in value)
        or _IDENTIFIER_PATTERN.fullmatch(value) is None
    ):
        raise BillingValidationError(
            f"{field_name} contains unsupported characters",
            details={"field": field_name},
        )
    return value


def ensure_utc(value: object, *, field_name: str) -> datetime:
    """Validate a datetime and normalize it to timezone-aware UTC."""

    if not isinstance(value, datetime):
        raise BillingValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


class BillingError(FlowForgeError):
    """Base class for all billing, pricing, tax, and invoice failures."""

    code = "BILLING_ERROR"


class BillingValidationError(ValidationError, BillingError):
    """Raised when billing input fails validation."""

    code = "BILLING_VALIDATION_ERROR"


class UnsupportedCurrencyError(BillingValidationError):
    """Raised when a currency code is malformed or not supported."""

    code = "UNSUPPORTED_CURRENCY"

    def __init__(self, currency: object, *, supported: tuple[str, ...] = ()) -> None:
        self.currency = currency
        details: dict[str, Any] = {
            "currency": currency if isinstance(currency, str) else repr(currency),
            "value_type": type(currency).__name__,
        }
        if supported:
            details["supported"] = list(supported)
        super().__init__(
            f"Unsupported currency {currency!r}; expected a supported ISO 4217 code",
            details=details,
        )


class CurrencyMismatchError(BillingError):
    """Raised when an operation combines amounts in different currencies."""

    code = "CURRENCY_MISMATCH"

    def __init__(self, *, expected: str, actual: str, operation: str = "operation") -> None:
        self.expected = expected
        self.actual = actual
        self.operation = operation
        super().__init__(
            f"Currency mismatch during {operation}: expected {expected}, got {actual}",
            details={"expected": expected, "actual": actual, "operation": operation},
        )


class InvalidRoundingModeError(BillingValidationError):
    """Raised when an unknown decimal rounding mode is supplied."""

    code = "INVALID_ROUNDING_MODE"

    def __init__(self, rounding: object) -> None:
        self.rounding = rounding
        super().__init__(
            f"Unsupported rounding mode {rounding!r}",
            details={"rounding": rounding if isinstance(rounding, str) else repr(rounding)},
        )


class PricingPlanError(BillingValidationError):
    """Raised when a pricing plan or tier definition is invalid."""

    code = "PRICING_PLAN_ERROR"


class RatingError(BillingError):
    """Raised when usage records cannot be rated together."""

    code = "RATING_ERROR"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, details=details)


class InvalidDiscountError(BillingValidationError):
    """Raised when a discount definition is invalid."""

    code = "INVALID_DISCOUNT"


class CouponError(BillingError):
    """Raised when a coupon cannot be redeemed."""

    code = "COUPON_ERROR"

    def __init__(self, code_value: str, *, reason: str, details: dict[str, Any] | None = None) -> None:
        self.coupon_code = code_value
        self.reason = reason
        payload: dict[str, Any] = {"coupon": code_value, "reason": reason}
        if details:
            payload.update(details)
        super().__init__(f"Coupon {code_value!r} cannot be applied: {reason}", details=payload)


class TaxError(BillingError):
    """Base class for tax calculation and lookup failures."""

    code = "TAX_ERROR"


class InvalidTaxRateError(BillingValidationError, TaxError):
    """Raised when a tax rate is outside the supported range."""

    code = "INVALID_TAX_RATE"


class TaxRegionNotFoundError(TaxError):
    """Raised when no tax rate is configured for a region."""

    code = "TAX_REGION_NOT_FOUND"

    def __init__(self, region: str) -> None:
        self.region = region
        super().__init__(
            f"No tax rate configured for region {region!r}",
            details={"region": region},
        )


class InvoiceError(BillingError):
    """Base class for invoice lifecycle and payment failures."""

    code = "INVOICE_ERROR"


class InvoiceValidationError(BillingValidationError, InvoiceError):
    """Raised when invoice input is malformed."""

    code = "INVOICE_VALIDATION_ERROR"


class InvalidInvoiceStateError(InvoiceError):
    """Raised when an operation is not allowed in the invoice's current state."""

    code = "INVALID_INVOICE_STATE"

    def __init__(self, *, invoice_id: str, status: str, operation: str) -> None:
        self.invoice_id = invoice_id
        self.status = status
        self.operation = operation
        super().__init__(
            f"Cannot {operation} invoice {invoice_id!r} while it is {status}",
            details={"invoice_id": invoice_id, "status": status, "operation": operation},
        )


class InvalidInvoiceTransitionError(InvoiceError):
    """Raised when an invoice status transition is not permitted."""

    code = "INVALID_INVOICE_TRANSITION"

    def __init__(
        self,
        *,
        invoice_id: str,
        current_status: str,
        target_status: str,
        reason: str | None = None,
    ) -> None:
        self.invoice_id = invoice_id
        self.current_status = current_status
        self.target_status = target_status
        self.reason = reason
        suffix = f": {reason}" if reason else ""
        super().__init__(
            f"Invoice {invoice_id!r} cannot transition from {current_status} "
            f"to {target_status}{suffix}",
            details={
                "invoice_id": invoice_id,
                "current_status": current_status,
                "target_status": target_status,
                "reason": reason,
            },
        )


class InvoicePaymentError(InvoiceError):
    """Base class for payment recording failures."""

    code = "INVOICE_PAYMENT_ERROR"


class OverpaymentError(InvoicePaymentError):
    """Raised when a payment exceeds the invoice's outstanding balance."""

    code = "OVERPAYMENT"

    def __init__(self, *, invoice_id: str, attempted: str, balance: str) -> None:
        self.invoice_id = invoice_id
        self.attempted = attempted
        self.balance = balance
        super().__init__(
            f"Payment {attempted} exceeds outstanding balance {balance} "
            f"on invoice {invoice_id!r}",
            details={
                "invoice_id": invoice_id,
                "attempted": attempted,
                "balance": balance,
            },
        )


class CreditError(BillingError):
    """Base class for credit ledger failures."""

    code = "CREDIT_ERROR"


class InsufficientCreditsError(CreditError):
    """Raised when an account lacks enough unexpired credits."""

    code = "INSUFFICIENT_CREDITS"

    def __init__(self, *, account_id: str, requested: str, available: str) -> None:
        self.account_id = account_id
        self.requested = requested
        self.available = available
        super().__init__(
            f"Account {account_id!r} has {available} credits but {requested} requested",
            details={
                "account_id": account_id,
                "requested": requested,
                "available": available,
            },
        )


class CreditValidationError(BillingValidationError, CreditError):
    """Raised when a credit grant or consumption request is invalid."""

    code = "CREDIT_VALIDATION_ERROR"


class SubscriptionError(BillingError):
    """Base class for subscription cycle and plan-change failures."""

    code = "SUBSCRIPTION_ERROR"


class SubscriptionValidationError(BillingValidationError, SubscriptionError):
    """Raised when subscription period or trial input is invalid."""

    code = "SUBSCRIPTION_VALIDATION_ERROR"


class ProrationError(BillingValidationError, SubscriptionError):
    """Raised when proration cannot be computed for a date or plan pair."""

    code = "PRORATION_ERROR"


__all__ = [
    "MAX_IDENTIFIER_LENGTH",
    "BillingError",
    "BillingValidationError",
    "CouponError",
    "CreditError",
    "CreditValidationError",
    "CurrencyMismatchError",
    "InsufficientCreditsError",
    "InvalidDiscountError",
    "InvalidInvoiceStateError",
    "InvalidInvoiceTransitionError",
    "InvalidRoundingModeError",
    "InvalidTaxRateError",
    "InvoiceError",
    "InvoicePaymentError",
    "InvoiceValidationError",
    "OverpaymentError",
    "PricingPlanError",
    "ProrationError",
    "RatingError",
    "SubscriptionError",
    "SubscriptionValidationError",
    "TaxError",
    "TaxRegionNotFoundError",
    "UnsupportedCurrencyError",
    "ensure_utc",
    "utc_now",
    "validate_identifier",
]
