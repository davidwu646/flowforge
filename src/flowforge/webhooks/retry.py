"""Exponential retry policy with full jitter and Retry-After parsing."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from ._validation import ensure_utc
from .errors import WebhookValidationError

DEFAULT_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset(
    {408, 429, *range(500, 600)}
)


def _validate_positive_number(value: object, *, field_name: str, allow_zero: bool = False) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) < (0.0 if allow_zero else 1e-9)
    ):
        comparator = "non-negative" if allow_zero else "positive"
        raise WebhookValidationError(
            f"{field_name} must be a finite {comparator} number",
            field=field_name,
            reason="invalid_retry_config",
        )
    return float(value)


def _resolve_jitter_source(rng: Any) -> Any:
    if rng is None:
        return random.Random()
    if isinstance(rng, (int, str, bytes, bytearray)):
        return random.Random(rng)
    return rng


def _sample_uniform(rng: Any, low: float, high: float) -> float:
    source = _resolve_jitter_source(rng)
    if callable(source):
        sample = source()
        if isinstance(sample, bool) or not isinstance(sample, (int, float)) or not math.isfinite(float(sample)):
            raise WebhookValidationError(
                "RNG callable must return a finite number",
                field="rng",
                reason="invalid_rng",
            )
        fraction = min(1.0, max(0.0, float(sample)))
        return low + (high - low) * fraction
    uniform = getattr(source, "uniform", None)
    if callable(uniform):
        sample = uniform(low, high)
        if isinstance(sample, bool) or not isinstance(sample, (int, float)) or not math.isfinite(float(sample)):
            raise WebhookValidationError(
                "RNG uniform() must return a finite number",
                field="rng",
                reason="invalid_rng",
            )
        return min(high, max(low, float(sample)))
    random_method = getattr(source, "random", None)
    if callable(random_method):
        sample = random_method()
        fraction = min(1.0, max(0.0, float(sample)))
        return low + (high - low) * fraction
    raise WebhookValidationError(
        "rng must be callable or expose uniform()/random()",
        field="rng",
        reason="invalid_rng",
    )


def retry_after_seconds(
    value: object,
    *,
    now: datetime | None = None,
) -> float | None:
    """Parse a Retry-After header as seconds or an HTTP-date.

    Returns ``None`` for missing or invalid values. Past HTTP-dates return 0.
    """

    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)) or float(value) < 0:
            return None
        return float(value)
    if isinstance(value, (bytes, bytearray)):
        try:
            text = bytes(value).decode("ascii").strip()
        except UnicodeDecodeError:
            return None
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if not text:
        return None
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        if not math.isfinite(numeric) or numeric < 0:
            return None
        return numeric
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    current = datetime.now(timezone.utc) if now is None else ensure_utc(now, field_name="now")
    return max(0.0, (parsed - current).total_seconds())


parse_retry_after = retry_after_seconds


def is_retryable_status(
    status_code: int,
    policy: RetryPolicy | None = None,
) -> bool:
    """Return whether *status_code* is retryable under *policy*."""

    if isinstance(status_code, bool) or not isinstance(status_code, int):
        raise WebhookValidationError(
            "status_code must be an integer",
            field="status_code",
            reason="invalid_status_code",
        )
    active = policy.retryable_status_codes if policy is not None else DEFAULT_RETRYABLE_STATUS_CODES
    return status_code in active


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Exponential full-jitter retry policy.

    Attempt numbers are one-based failed-attempt numbers: attempt 1 uses the
    base delay as its exponential cap, attempt 2 doubles it, and so on up to
    ``max_delay_seconds``. Full jitter samples uniformly in ``[0, cap]``.
    """

    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 300.0
    max_attempts: int = 5
    retryable_status_codes: frozenset[int] = field(
        default_factory=lambda: DEFAULT_RETRYABLE_STATUS_CODES
    )

    def __post_init__(self) -> None:
        base = _validate_positive_number(
            self.base_delay_seconds,
            field_name="base_delay_seconds",
        )
        maximum = _validate_positive_number(
            self.max_delay_seconds,
            field_name="max_delay_seconds",
        )
        if maximum < base:
            raise WebhookValidationError(
                "max_delay_seconds must be greater than or equal to base_delay_seconds",
                field="max_delay_seconds",
                reason="invalid_retry_config",
            )
        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or not 1 <= self.max_attempts <= 20
        ):
            raise WebhookValidationError(
                "max_attempts must be an integer between 1 and 20",
                field="max_attempts",
                reason="invalid_retry_config",
            )
        if isinstance(self.retryable_status_codes, (str, bytes, bytearray)) or not hasattr(
            self.retryable_status_codes, "__iter__"
        ):
            raise WebhookValidationError(
                "retryable_status_codes must be an iterable of HTTP status codes",
                field="retryable_status_codes",
                reason="invalid_retry_config",
            )
        codes: set[int] = set()
        for code in self.retryable_status_codes:
            if isinstance(code, bool) or not isinstance(code, int) or not 100 <= code <= 599:
                raise WebhookValidationError(
                    "retryable_status_codes must contain integers from 100 to 599",
                    field="retryable_status_codes",
                    reason="invalid_retry_config",
                )
            codes.add(code)
        object.__setattr__(self, "base_delay_seconds", base)
        object.__setattr__(self, "max_delay_seconds", maximum)
        object.__setattr__(self, "retryable_status_codes", frozenset(codes))

    @property
    def base(self) -> float:
        return self.base_delay_seconds

    @property
    def cap(self) -> float:
        return self.max_delay_seconds

    def backoff_cap(self, attempt: int) -> float:
        """Return the unjittered exponential cap for failed *attempt*."""

        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            raise WebhookValidationError(
                "attempt must be a positive integer",
                field="attempt",
                reason="invalid_attempt",
            )
        exponent = min(attempt - 1, 60)
        return min(self.max_delay_seconds, self.base_delay_seconds * (2 ** exponent))

    def delay_seconds(self, attempt: int, *, rng: Any = None) -> float:
        """Return a full-jitter delay in ``[0, backoff_cap(attempt)]``."""

        cap = self.backoff_cap(attempt)
        return _sample_uniform(rng, 0.0, cap)

    def next_delay(
        self,
        attempt: int,
        *,
        rng: Any = None,
        retry_after: object = None,
        now: datetime | None = None,
    ) -> float:
        """Compute the next delay, honoring a valid Retry-After header."""

        parsed = retry_after_seconds(retry_after, now=now)
        if parsed is not None:
            return parsed
        return self.delay_seconds(attempt, rng=rng)

    def should_retry(
        self,
        attempt: int,
        *,
        retryable: bool = True,
    ) -> bool:
        """Return whether another attempt is allowed after *attempt*."""

        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
            raise WebhookValidationError(
                "attempt must be a non-negative integer",
                field="attempt",
                reason="invalid_attempt",
            )
        return retryable and attempt < self.max_attempts

    def is_retryable_status(self, status_code: int) -> bool:
        return is_retryable_status(status_code, self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_delay_seconds": self.base_delay_seconds,
            "max_delay_seconds": self.max_delay_seconds,
            "max_attempts": self.max_attempts,
            "retryable_status_codes": sorted(self.retryable_status_codes),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RetryPolicy:
        if not isinstance(raw, dict):
            raise WebhookValidationError(
                "retry policy state must be an object",
                field="retry_policy",
                reason="not_a_mapping",
            )
        known = {
            "base_delay_seconds",
            "max_delay_seconds",
            "max_attempts",
            "retryable_status_codes",
        }
        unknown = sorted(set(raw) - known)
        if unknown:
            raise WebhookValidationError(
                f"retry policy contains unknown field {unknown[0]!r}",
                field="retry_policy",
                reason="unknown_field",
            )
        codes = raw.get("retryable_status_codes", sorted(DEFAULT_RETRYABLE_STATUS_CODES))
        if not isinstance(codes, list):
            raise WebhookValidationError(
                "retryable_status_codes must be a list",
                field="retry_policy",
                reason="invalid_retry_config",
            )
        return cls(
            base_delay_seconds=raw.get("base_delay_seconds", 1.0),  # type: ignore[arg-type]
            max_delay_seconds=raw.get("max_delay_seconds", 300.0),  # type: ignore[arg-type]
            max_attempts=raw.get("max_attempts", 5),  # type: ignore[arg-type]
            retryable_status_codes=frozenset(codes),
        )


__all__ = [
    "DEFAULT_RETRYABLE_STATUS_CODES",
    "RetryPolicy",
    "is_retryable_status",
    "parse_retry_after",
    "retry_after_seconds",
]
