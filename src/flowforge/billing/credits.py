"""Credit grants, FIFO consumption, expiry, and balance queries."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from threading import RLock
from typing import Any

from .errors import (
    BillingValidationError,
    CreditValidationError,
    CurrencyMismatchError,
    InsufficientCreditsError,
    ensure_utc,
    utc_now,
    validate_identifier,
)
from .money import Currency, Money, resolve_currency


@dataclass(frozen=True, slots=True)
class CreditLot:
    """One granted credit lot with an immutable remaining balance snapshot."""

    lot_id: str
    account_id: str
    initial_amount: Money
    remaining_amount: Money
    granted_at: datetime
    expires_at: datetime | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.lot_id, field_name="lot_id")
        validate_identifier(self.account_id, field_name="account_id")
        if not isinstance(self.initial_amount, Money) or not self.initial_amount.is_positive:
            raise CreditValidationError("initial_amount must be a positive Money")
        if not isinstance(self.remaining_amount, Money):
            raise CreditValidationError("remaining_amount must be Money")
        if self.remaining_amount.currency != self.initial_amount.currency:
            raise CurrencyMismatchError(
                expected=self.initial_amount.currency.code,
                actual=self.remaining_amount.currency.code,
                operation="credit lot",
            )
        if self.remaining_amount.is_negative or self.remaining_amount > self.initial_amount:
            raise CreditValidationError("remaining_amount must be between zero and initial_amount")
        granted = ensure_utc(self.granted_at, field_name="granted_at")
        object.__setattr__(self, "granted_at", granted)
        if self.expires_at is not None:
            expires = ensure_utc(self.expires_at, field_name="expires_at")
            if expires <= granted:
                raise CreditValidationError("expires_at must be after granted_at")
            object.__setattr__(self, "expires_at", expires)
        if self.note is not None:
            if not isinstance(self.note, str) or len(self.note) > 256:
                raise CreditValidationError("note must be a string of at most 256 characters")

    @property
    def currency(self) -> Currency:
        return self.initial_amount.currency

    @property
    def is_exhausted(self) -> bool:
        return self.remaining_amount.is_zero

    def is_expired(self, now: datetime | None = None) -> bool:
        """Return whether the lot has expired at *now* (expiry is inclusive)."""

        if self.expires_at is None:
            return False
        moment = ensure_utc(now, field_name="now") if now is not None else utc_now()
        return moment >= self.expires_at

    def available_amount(self, now: datetime | None = None) -> Money:
        """Return remaining credits, or zero when expired at *now*."""

        if self.is_expired(now):
            return Money.zero(self.currency)
        return self.remaining_amount

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "account_id": self.account_id,
            "initial_amount": self.initial_amount.to_dict(),
            "remaining_amount": self.remaining_amount.to_dict(),
            "granted_at": self.granted_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at is not None else None,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class CreditApplication:
    """Credits consumed from one FIFO lot."""

    lot_id: str
    amount: Money
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CreditConsumption:
    """Result of consuming credits from an account."""

    account_id: str
    requested: Money
    consumed: Money
    applications: tuple[CreditApplication, ...]
    remaining_balance: Money
    consumed_at: datetime

    @property
    def shortfall(self) -> Money:
        return self.requested - self.consumed

    @property
    def is_partial(self) -> bool:
        return self.consumed < self.requested


class CreditLedger:
    """Thread-safe FIFO credit ledger with expiring lots and one currency per account."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        if clock is not None and not callable(clock):
            raise BillingValidationError("clock must be callable")
        self._clock = clock if clock is not None else utc_now
        self._lots: dict[str, CreditLot] = {}
        self._next_lot = 1
        self._lock = RLock()

    def _now(self, now: datetime | None) -> datetime:
        return ensure_utc(self._clock() if now is None else now, field_name="now")

    def _account_lots(self, account_id: str) -> tuple[CreditLot, ...]:
        return tuple(
            sorted(
                (lot for lot in self._lots.values() if lot.account_id == account_id),
                key=lambda lot: (lot.granted_at, lot.lot_id),
            )
        )

    def _balance_unlocked(self, account_id: str, moment: datetime, currency: Currency) -> Money:
        total = Money.zero(currency)
        for lot in self._account_lots(account_id):
            total = total + lot.available_amount(moment)
        return total

    def account_currency(self, account_id: str) -> Currency | None:
        """Return the account's credit currency, or None when it has no lots."""

        validate_identifier(account_id, field_name="account_id")
        with self._lock:
            lots = self._account_lots(account_id)
        return lots[0].currency if lots else None

    def grant(
        self,
        account_id: str,
        amount: Money,
        *,
        expires_at: datetime | None = None,
        granted_at: datetime | None = None,
        lot_id: str | None = None,
        note: str | None = None,
    ) -> CreditLot:
        """Grant a new credit lot to an account."""

        validate_identifier(account_id, field_name="account_id")
        if not isinstance(amount, Money) or not amount.is_positive:
            raise CreditValidationError("credit amount must be a positive Money")
        moment = self._now(granted_at)
        expiry = ensure_utc(expires_at, field_name="expires_at") if expires_at is not None else None
        if expiry is not None and expiry <= moment:
            raise CreditValidationError("expires_at must be after granted_at")
        if note is not None and (not isinstance(note, str) or len(note) > 256):
            raise CreditValidationError("note must be a string of at most 256 characters")
        with self._lock:
            existing = self._account_lots(account_id)
            if existing and existing[0].currency != amount.currency:
                raise CurrencyMismatchError(
                    expected=existing[0].currency.code,
                    actual=amount.currency.code,
                    operation="credit grant",
                )
            if lot_id is None:
                while True:
                    candidate = f"CRD-{self._next_lot:06d}"
                    self._next_lot += 1
                    if candidate not in self._lots:
                        resolved_id = candidate
                        break
            else:
                resolved_id = validate_identifier(lot_id, field_name="lot_id")
                if resolved_id in self._lots:
                    raise CreditValidationError(
                        "lot_id already exists",
                        details={"lot_id": resolved_id},
                    )
            lot = CreditLot(
                lot_id=resolved_id,
                account_id=account_id,
                initial_amount=amount,
                remaining_amount=amount,
                granted_at=moment,
                expires_at=expiry,
                note=note,
            )
            self._lots[resolved_id] = lot
            return lot

    def lots(
        self,
        account_id: str,
        *,
        include_expired: bool = True,
        now: datetime | None = None,
    ) -> tuple[CreditLot, ...]:
        """Return account lots in FIFO order."""

        validate_identifier(account_id, field_name="account_id")
        moment = self._now(now) if not include_expired else None
        with self._lock:
            lots = self._account_lots(account_id)
        if not include_expired and moment is not None:
            return tuple(lot for lot in lots if not lot.is_expired(moment))
        return lots

    def available_lots(self, account_id: str, *, now: datetime | None = None) -> tuple[CreditLot, ...]:
        """Return unexpired lots with a positive remaining balance in FIFO order."""

        moment = self._now(now)
        return tuple(
            lot
            for lot in self.lots(account_id, include_expired=False, now=moment)
            if lot.remaining_amount.is_positive
        )

    def balance(
        self,
        account_id: str,
        *,
        now: datetime | None = None,
        currency: Currency | str | None = None,
    ) -> Money:
        """Return the account's unexpired credit balance."""

        validate_identifier(account_id, field_name="account_id")
        moment = self._now(now)
        with self._lock:
            lots = self._account_lots(account_id)
            if not lots:
                return Money.zero(currency if currency is not None else "USD")
            account_currency = lots[0].currency
            if currency is not None and resolve_currency(currency) != account_currency:
                raise CurrencyMismatchError(
                    expected=account_currency.code,
                    actual=resolve_currency(currency).code,
                    operation="credit balance",
                )
            return self._balance_unlocked(account_id, moment, account_currency)

    def has_sufficient(
        self,
        account_id: str,
        amount: Money,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Return whether unexpired credits cover *amount*."""

        if not isinstance(amount, Money) or amount.is_negative:
            raise CreditValidationError("amount must be a non-negative Money")
        return self.balance(account_id, now=now, currency=amount.currency) >= amount

    def consume(
        self,
        account_id: str,
        amount: Money,
        *,
        now: datetime | None = None,
        allow_partial: bool = False,
    ) -> CreditConsumption:
        """Consume credits FIFO from the earliest unexpired lots."""

        validate_identifier(account_id, field_name="account_id")
        if not isinstance(amount, Money) or not amount.is_positive:
            raise CreditValidationError("consumption amount must be a positive Money")
        if not isinstance(allow_partial, bool):
            raise CreditValidationError("allow_partial must be a boolean")
        moment = self._now(now)
        with self._lock:
            lots = self._account_lots(account_id)
            if lots and lots[0].currency != amount.currency:
                raise CurrencyMismatchError(
                    expected=lots[0].currency.code,
                    actual=amount.currency.code,
                    operation="credit consumption",
                )
            available = (
                self._balance_unlocked(account_id, moment, lots[0].currency)
                if lots
                else Money.zero(amount.currency)
            )
            planned: list[tuple[CreditLot, Money]] = []
            needed = amount.amount
            for lot in lots:
                if needed <= 0:
                    break
                if lot.is_expired(moment) or lot.remaining_amount.is_zero:
                    continue
                take_amount = min(lot.remaining_amount.amount, needed)
                if take_amount > 0:
                    take = Money(take_amount, amount.currency)
                    planned.append((lot, take))
                    needed -= take_amount
            consumed = amount - Money(needed, amount.currency)
            if needed > 0 and not allow_partial:
                raise InsufficientCreditsError(
                    account_id=account_id,
                    requested=format(amount.amount, "f"),
                    available=format(available.amount, "f"),
                )
            applications: list[CreditApplication] = []
            for lot, take in planned:
                updated = replace(lot, remaining_amount=lot.remaining_amount - take)
                self._lots[lot.lot_id] = updated
                applications.append(
                    CreditApplication(lot_id=lot.lot_id, amount=take, expires_at=lot.expires_at)
                )
            remaining = self._balance_unlocked(account_id, moment, amount.currency)
            return CreditConsumption(
                account_id=account_id,
                requested=amount,
                consumed=consumed,
                applications=tuple(applications),
                remaining_balance=remaining,
                consumed_at=moment,
            )

    def expire(
        self,
        account_id: str,
        *,
        now: datetime | None = None,
        currency: Currency | str | None = None,
    ) -> Money:
        """Zero out expired lots for an account and return the expired total."""

        validate_identifier(account_id, field_name="account_id")
        moment = self._now(now)
        with self._lock:
            lots = self._account_lots(account_id)
            if not lots:
                return Money.zero(currency if currency is not None else "USD")
            account_currency = lots[0].currency
            if currency is not None and resolve_currency(currency) != account_currency:
                raise CurrencyMismatchError(
                    expected=account_currency.code,
                    actual=resolve_currency(currency).code,
                    operation="credit expiry",
                )
            expired_total = Money.zero(account_currency)
            for lot in lots:
                if lot.is_expired(moment) and lot.remaining_amount.is_positive:
                    expired_total = expired_total + lot.remaining_amount
                    self._lots[lot.lot_id] = replace(lot, remaining_amount=Money.zero(account_currency))
            return expired_total

    def granted_total(
        self,
        account_id: str,
        *,
        currency: Currency | str | None = None,
    ) -> Money:
        """Return the sum of all initial credit grants for an account."""

        validate_identifier(account_id, field_name="account_id")
        with self._lock:
            lots = self._account_lots(account_id)
        if not lots:
            return Money.zero(currency if currency is not None else "USD")
        account_currency = lots[0].currency
        if currency is not None and resolve_currency(currency) != account_currency:
            raise CurrencyMismatchError(
                expected=account_currency.code,
                actual=resolve_currency(currency).code,
                operation="credit granted total",
            )
        return Money.total((lot.initial_amount for lot in lots), currency=account_currency)


__all__ = [
    "CreditApplication",
    "CreditConsumption",
    "CreditLedger",
    "CreditLot",
]
