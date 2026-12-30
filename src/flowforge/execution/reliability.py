"""Reliability primitives for distributed task execution.

The module provides deterministic, dependency-free building blocks that are
safe to share between worker threads:

* :class:`RetryPolicy` computes bounded backoff schedules and decides whether
  a failed attempt is retryable.
* :class:`RetryBudget` implements a Finagle-style token bucket combining a
  minimum retry allowance per window with credits earned from successes.
* :class:`CircuitBreaker` tracks rolling failures and fails fast with a
  ``retry_after`` hint while the circuit is open.
* :class:`Bulkhead` bounds concurrent work and records queue/timeout
  rejections.
* :class:`TimeoutPolicy` derives per-attempt deadlines from an overall
  deadline.

Clocks, random number generators, and callback boundaries are injectable so
behaviour can be tested deterministically without sleeping.
"""

from __future__ import annotations

import inspect
import math
import random
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any, Final, Protocol, TypeAlias, TypeVar, runtime_checkable

from .errors import ExecutionError, ExecutionValidationError

T = TypeVar("T")

Duration: TypeAlias = float | int | timedelta

DEFAULT_RETRYABLE_EXCEPTION_TYPES: Final[frozenset[str]] = frozenset(
    {
        "TimeoutError",
        "ConnectionError",
        "ConnectionResetError",
        "ConnectionRefusedError",
        "ConnectionAbortedError",
        "BrokenPipeError",
        "TransientError",
        "ServiceUnavailableError",
        "TooManyRequestsError",
        "RateLimitError",
    }
)
DEFAULT_NON_RETRYABLE_EXCEPTION_TYPES: Final[frozenset[str]] = frozenset(
    {
        "ValueError",
        "TypeError",
        "KeyError",
        "AttributeError",
        "AssertionError",
        "NotImplementedError",
        "PermissionError",
        "FileNotFoundError",
    }
)
DEFAULT_RETRYABLE_STATUS_RANGES: Final[tuple[tuple[int, int], ...]] = (
    (408, 408),
    (429, 429),
    (500, 599),
)
DEFAULT_NON_RETRYABLE_STATUS_CODES: Final[frozenset[int]] = frozenset(
    {400, 401, 403, 404, 405, 409, 410, 422}
)


class ReliabilityError(ExecutionError):
    """Base class for reliability-control failures."""

    code = "RELIABILITY_ERROR"


class CircuitOpenError(ReliabilityError):
    """Raised when a call is rejected because its circuit breaker is open."""

    code = "CIRCUIT_OPEN"

    def __init__(
        self,
        circuit_name: str,
        *,
        retry_after: float | None = None,
        state: CircuitState | None = None,
    ) -> None:
        self.circuit_name = circuit_name
        self.retry_after = (
            None if retry_after is None else max(0.0, float(retry_after))
        )
        self.state = CircuitState.OPEN if state is None else state
        suffix = (
            ""
            if self.retry_after is None
            else f"; retry after {self.retry_after:.3f}s"
        )
        super().__init__(
            f"Circuit {circuit_name!r} is open{suffix}",
            details={
                "circuit": circuit_name,
                "retry_after": self.retry_after,
                "state": str(self.state),
            },
        )

    @property
    def retry_after_seconds(self) -> float | None:
        """Alias for :attr:`retry_after` expressed in seconds."""

        return self.retry_after


class BulkheadRejectedError(ReliabilityError):
    """Raised when a bulkhead cannot admit work within its queue policy."""

    code = "BULKHEAD_REJECTED"

    def __init__(
        self,
        bulkhead_name: str,
        *,
        reason: str,
        queue_timeout: float,
        retry_after: float | None = None,
    ) -> None:
        self.bulkhead_name = bulkhead_name
        self.reason = reason
        self.queue_timeout = queue_timeout
        self.retry_after = retry_after
        super().__init__(
            f"Bulkhead {bulkhead_name!r} rejected work ({reason})",
            details={
                "bulkhead": bulkhead_name,
                "reason": reason,
                "queue_timeout": queue_timeout,
                "retry_after": retry_after,
            },
        )


class BulkheadStateError(ReliabilityError):
    """Raised when a bulkhead slot is released without a matching acquire."""

    code = "BULKHEAD_STATE_ERROR"


class RetryStrategy(StrEnum):
    """Supported retry backoff strategies."""

    FIXED = "fixed"
    LINEAR = "linear"
    EXPONENTIAL = "exponential"
    EXPONENTIAL_FULL_JITTER = "exponential_full_jitter"
    DECORRELATED_JITTER = "decorrelated_jitter"


BackoffStrategy = RetryStrategy


class CircuitState(StrEnum):
    """State of a :class:`CircuitBreaker`."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@runtime_checkable
class RandomSource(Protocol):
    """Minimal RNG contract used by jittered backoff strategies."""

    def uniform(self, a: float, b: float) -> float:
        """Return a random value in ``[a, b]``."""


@runtime_checkable
class MonotonicClock(Protocol):
    """Clock returning monotonic seconds for timeout and window calculations."""

    def monotonic(self) -> float:
        """Return the current monotonic timestamp."""


@runtime_checkable
class DatetimeClock(Protocol):
    """Clock returning timezone-aware datetimes."""

    def now(self) -> datetime:
        """Return the current UTC timestamp."""


MonotonicClockLike: TypeAlias = (
    MonotonicClock | DatetimeClock | Callable[[], float | datetime] | None
)
DatetimeClockLike: TypeAlias = DatetimeClock | Callable[[], datetime] | None
StateChangeCallback: TypeAlias = Callable[..., None]


def _validate_nonempty_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExecutionValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if "\x00" in value:
        raise ExecutionValidationError(
            f"{field_name} must not contain NUL characters",
            details={"field": field_name},
        )
    return value


def _coerce_finite_float(
    value: object,
    *,
    field_name: str,
    minimum: float | None = None,
    exclusive_minimum: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExecutionValidationError(
            f"{field_name} must be a finite number",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    number = float(value)
    if not math.isfinite(number):
        raise ExecutionValidationError(
            f"{field_name} must be finite",
            details={"field": field_name},
        )
    if minimum is not None:
        if exclusive_minimum and number <= minimum:
            raise ExecutionValidationError(
                f"{field_name} must be greater than {minimum}",
                details={"field": field_name, "value": number, "minimum": minimum},
            )
        if not exclusive_minimum and number < minimum:
            raise ExecutionValidationError(
                f"{field_name} must be at least {minimum}",
                details={"field": field_name, "value": number, "minimum": minimum},
            )
    return number


def _coerce_positive_int(value: object, *, field_name: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ExecutionValidationError(
            f"{field_name} must be an integer >= {minimum}",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _coerce_duration_seconds(
    value: Duration,
    *,
    field_name: str,
    minimum: float = 0.0,
) -> float:
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
    else:
        return _coerce_finite_float(value, field_name=field_name, minimum=minimum)
    if not math.isfinite(seconds) or seconds < minimum:
        raise ExecutionValidationError(
            f"{field_name} must be at least {minimum} seconds",
            details={"field": field_name, "seconds": seconds},
        )
    return seconds


def _normalize_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ExecutionValidationError(
            f"{field_name} must be a timezone-aware datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value.astimezone(timezone.utc)


def _resolve_datetime_clock(clock: DatetimeClockLike) -> Callable[[], datetime]:
    if clock is None:
        return lambda: datetime.now(timezone.utc)
    if hasattr(clock, "now") and callable(getattr(clock, "now")):
        raw = clock.now  # type: ignore[union-attr]
    elif callable(clock):
        raw = clock
    else:
        raise ExecutionValidationError(
            "clock must provide now() or be callable",
            details={"value_type": type(clock).__name__},
        )

    def read() -> datetime:
        return _normalize_datetime(raw(), field_name="clock")

    return read


def _resolve_monotonic_clock(clock: MonotonicClockLike) -> Callable[[], float]:
    if clock is None:
        return time.monotonic
    if hasattr(clock, "monotonic") and callable(getattr(clock, "monotonic")):
        raw = clock.monotonic  # type: ignore[union-attr]
    elif hasattr(clock, "now") and callable(getattr(clock, "now")):
        raw = clock.now  # type: ignore[union-attr]
    elif callable(clock):
        raw = clock
    else:
        raise ExecutionValidationError(
            "clock must provide monotonic()/now() or be callable",
            details={"value_type": type(clock).__name__},
        )

    def read() -> float:
        value = raw()
        if isinstance(value, datetime):
            return _normalize_datetime(value, field_name="clock").timestamp()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ExecutionValidationError(
                "clock must return a finite number of seconds or a datetime",
                details={"value_type": type(value).__name__},
            )
        number = float(value)
        if not math.isfinite(number):
            raise ExecutionValidationError("clock returned a non-finite value")
        return number

    return read


def _coerce_string_set(value: object, *, field_name: str) -> frozenset[str]:
    if isinstance(value, (str, bytes)):
        raise ExecutionValidationError(
            f"{field_name} must be an iterable of strings, not a string",
            details={"field": field_name},
        )
    if not isinstance(value, Iterable):
        raise ExecutionValidationError(
            f"{field_name} must be an iterable of strings",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    normalized: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ExecutionValidationError(
                f"{field_name} must contain only non-empty strings",
                details={"field": field_name, "value_type": type(item).__name__},
            )
        normalized.add(item.strip())
    return frozenset(normalized)


def _coerce_status_code(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 599:
        raise ExecutionValidationError(
            f"{field_name} entries must be HTTP-like status codes in 100..599",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _coerce_status_codes(value: object, *, field_name: str) -> frozenset[int]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ExecutionValidationError(
            f"{field_name} must be an iterable of status codes",
            details={"field": field_name},
        )
    return frozenset(_coerce_status_code(item, field_name=field_name) for item in value)


def _coerce_status_ranges(
    value: object,
    *,
    field_name: str,
) -> tuple[tuple[int, int], ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ExecutionValidationError(
            f"{field_name} must be an iterable of (low, high) pairs",
            details={"field": field_name},
        )
    ranges: list[tuple[int, int]] = []
    for item in value:
        if not isinstance(item, Iterable) or isinstance(item, (str, bytes)):
            raise ExecutionValidationError(
                f"{field_name} entries must be (low, high) pairs",
                details={"field": field_name},
            )
        pair = tuple(item)
        if len(pair) != 2:
            raise ExecutionValidationError(
                f"{field_name} entries must contain exactly two values",
                details={"field": field_name},
            )
        low = _coerce_status_code(pair[0], field_name=field_name)
        high = _coerce_status_code(pair[1], field_name=field_name)
        if low > high:
            raise ExecutionValidationError(
                f"{field_name} range low must not exceed high",
                details={"field": field_name, "low": low, "high": high},
            )
        ranges.append((low, high))
    return tuple(sorted(ranges))


def parse_retry_after(
    value: object,
    *,
    now: datetime | None = None,
) -> float | None:
    """Parse a Retry-After hint into non-negative seconds.

    ``value`` may be a number, numeric string, ``timedelta``, or an HTTP-date
    string such as ``Wed, 21 Oct 2015 07:28:00 GMT``. HTTP-dates are converted
    relative to ``now`` (defaulting to the current UTC time). Malformed values
    return ``None`` instead of raising, matching the best-effort nature of
    server hints.
    """

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
        return max(0.0, seconds) if math.isfinite(seconds) else None
    if isinstance(value, (int, float)):
        seconds = float(value)
        return max(0.0, seconds) if math.isfinite(seconds) else None
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        return max(0.0, numeric) if math.isfinite(numeric) else None

    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    current = (
        datetime.now(timezone.utc)
        if now is None
        else _normalize_datetime(now, field_name="now")
    )
    delta = (parsed - current).total_seconds()
    if not math.isfinite(delta):
        return None
    return max(0.0, delta)


def _mapping_retry_after(mapping: Mapping[object, object]) -> list[object]:
    candidates: list[object] = []
    for key, value in mapping.items():
        if isinstance(key, str) and key.strip().lower().replace("_", "-") in {
            "retry-after",
            "retry-after-seconds",
        }:
            candidates.append(value)
    headers = mapping.get("headers")
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if isinstance(key, str) and key.strip().lower() == "retry-after":
                candidates.append(value)
    details = mapping.get("details")
    if isinstance(details, Mapping):
        for key, value in details.items():
            if isinstance(key, str) and key.strip().lower().replace("_", "-") in {
                "retry-after",
                "retry-after-seconds",
            }:
                candidates.append(value)
        nested_headers = details.get("headers")
        if isinstance(nested_headers, Mapping):
            for key, value in nested_headers.items():
                if isinstance(key, str) and key.strip().lower() == "retry-after":
                    candidates.append(value)
    return candidates


def extract_retry_after(
    error: object,
    *,
    now: datetime | None = None,
) -> float | None:
    """Extract and parse a Retry-After hint from an exception or mapping.

    Supported locations include ``retry_after``, ``retry_after_seconds``,
    case-insensitive ``headers['Retry-After']``, ``details`` mappings, and
    ``response.headers``.
    """

    if error is None:
        return None
    candidates: list[object] = []
    if isinstance(error, Mapping):
        candidates.extend(_mapping_retry_after(error))
    else:
        for attr in ("retry_after", "retry_after_seconds"):
            if hasattr(error, attr):
                candidates.append(getattr(error, attr))
        headers = getattr(error, "headers", None)
        if isinstance(headers, Mapping):
            for key, value in headers.items():
                if isinstance(key, str) and key.strip().lower() == "retry-after":
                    candidates.append(value)
        details = getattr(error, "details", None)
        if isinstance(details, Mapping):
            candidates.extend(_mapping_retry_after(details))
        response = getattr(error, "response", None)
        if response is not None:
            if isinstance(response, Mapping):
                candidates.extend(_mapping_retry_after(response))
            else:
                for attr in ("retry_after", "retry_after_seconds"):
                    if hasattr(response, attr):
                        candidates.append(getattr(response, attr))
                response_headers = getattr(response, "headers", None)
                if isinstance(response_headers, Mapping):
                    for key, value in response_headers.items():
                        if isinstance(key, str) and key.strip().lower() == "retry-after":
                            candidates.append(value)

    for candidate in candidates:
        if candidate is None:
            continue
        parsed = parse_retry_after(candidate, now=now)
        if parsed is not None:
            return parsed
    return None


@dataclass(frozen=True, slots=True)
class ErrorClassification:
    """Result of classifying an error for retry decisions."""

    retryable: bool
    reason: str
    error_type: str = ""
    error_code: str | None = None
    status_code: int | None = None
    retry_after: float | None = None

    @property
    def retry_after_seconds(self) -> float | None:
        """Alias for :attr:`retry_after` in seconds."""

        return self.retry_after

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "retryable": self.retryable,
            "reason": self.reason,
            "error_type": self.error_type,
            "error_code": self.error_code,
            "status_code": self.status_code,
            "retry_after": self.retry_after,
        }


@dataclass(frozen=True, slots=True)
class RetryDecision:
    """Decision returned by :meth:`RetryPolicy.should_retry`."""

    retry: bool
    reason: str
    delay: float = 0.0
    retry_after: float | None = None
    attempt: int = 0
    elapsed: float = 0.0
    classification: ErrorClassification | None = None

    @property
    def should_retry(self) -> bool:
        """Alias for :attr:`retry`."""

        return self.retry

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "retry": self.retry,
            "reason": self.reason,
            "delay": self.delay,
            "retry_after": self.retry_after,
            "attempt": self.attempt,
            "elapsed": self.elapsed,
            "classification": (
                None if self.classification is None else self.classification.to_dict()
            ),
        }


def _exception_type_names(error: object) -> tuple[str, ...]:
    if isinstance(error, BaseException):
        names: list[str] = []
        for cls in type(error).__mro__:
            name = getattr(cls, "__name__", "")
            if name in {"object", "BaseException"} or not name:
                continue
            if name not in names:
                names.append(name)
        return tuple(names)
    if isinstance(error, Mapping):
        raw = error.get("error_type", error.get("type"))
        if isinstance(raw, str) and raw.strip():
            return (raw.strip().rsplit(".", 1)[-1],)
        return ()
    raw = getattr(error, "error_type", None)
    if isinstance(raw, str) and raw.strip():
        return (raw.strip().rsplit(".", 1)[-1],)
    return (type(error).__name__,)


def _extract_error_code(error: object) -> str | None:
    values: list[object] = []
    if isinstance(error, Mapping):
        values.extend(error.get(key) for key in ("error_code", "code"))
    else:
        for attr in ("error_code", "code"):
            if hasattr(error, attr):
                values.append(getattr(error, attr))
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _coerce_status_value(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 100 <= value <= 599 else None
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if 100 <= number <= 599 else None
    return None


def _extract_status_code(error: object) -> int | None:
    sources: list[object] = []
    if isinstance(error, Mapping):
        sources.append(error)
        for nested_key in ("details", "context", "response"):
            nested = error.get(nested_key)
            if nested is not None:
                sources.append(nested)
    else:
        sources.append(error)
        for attr in ("details", "response"):
            nested = getattr(error, attr, None)
            if nested is not None:
                sources.append(nested)

    for source in sources:
        if isinstance(source, Mapping):
            for key in (
                "status_code",
                "status",
                "http_status",
                "http_status_code",
                "code",
            ):
                status = _coerce_status_value(source.get(key))
                if status is not None:
                    return status
        else:
            for attr in (
                "status_code",
                "status",
                "http_status",
                "http_status_code",
                "code",
            ):
                status = _coerce_status_value(getattr(source, attr, None))
                if status is not None:
                    return status
    return None


def _code_matches(code: str, configured: frozenset[str]) -> bool:
    if code in configured:
        return True
    folded = code.casefold()
    return any(item.casefold() == folded for item in configured)


def _status_matches(
    status: int,
    codes: frozenset[int],
    ranges: tuple[tuple[int, int], ...],
) -> bool:
    if status in codes:
        return True
    return any(low <= status <= high for low, high in ranges)


def _uniform(rng: RandomSource | None, low: float, high: float) -> float:
    if high <= low:
        return low
    if rng is None:
        return random.uniform(low, high)
    uniform_fn = getattr(rng, "uniform", None)
    if callable(uniform_fn):
        value = float(uniform_fn(low, high))
    else:
        random_fn = getattr(rng, "random", None)
        if not callable(random_fn):
            raise ExecutionValidationError(
                "rng must provide uniform(a, b) or random()",
                details={"value_type": type(rng).__name__},
            )
        value = low + float(random_fn()) * (high - low)
    if not math.isfinite(value):
        raise ExecutionValidationError("rng returned a non-finite value")
    return min(high, max(low, value))


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Bounded retry policy with error classification and Retry-After support.

    ``attempt`` arguments are 1-based and identify the attempt that just
    failed. ``max_attempts`` is the total number of attempts allowed, so a
    policy with ``max_attempts=3`` retries after attempts 1 and 2 and stops
    after attempt 3. The non-retryable denylist always wins over the
    retryable allowlist.
    """

    strategy: RetryStrategy = RetryStrategy.EXPONENTIAL
    base_delay: float = 0.1
    max_delay: float = 30.0
    multiplier: float = 2.0
    max_attempts: int = 3
    max_elapsed: float | None = None
    retryable_exception_types: frozenset[str] = DEFAULT_RETRYABLE_EXCEPTION_TYPES
    non_retryable_exception_types: frozenset[str] = DEFAULT_NON_RETRYABLE_EXCEPTION_TYPES
    retryable_error_codes: frozenset[str] = frozenset()
    non_retryable_error_codes: frozenset[str] = frozenset()
    retryable_status_codes: frozenset[int] = frozenset()
    retryable_status_ranges: tuple[tuple[int, int], ...] = DEFAULT_RETRYABLE_STATUS_RANGES
    non_retryable_status_codes: frozenset[int] = DEFAULT_NON_RETRYABLE_STATUS_CODES
    non_retryable_status_ranges: tuple[tuple[int, int], ...] = ()
    retry_unknown: bool = False

    def __post_init__(self) -> None:
        strategy = self.strategy
        if isinstance(strategy, str):
            try:
                strategy = RetryStrategy(strategy.strip().lower())
            except ValueError:
                try:
                    strategy = RetryStrategy[strategy.strip().upper()]
                except KeyError as exc:
                    raise ExecutionValidationError(
                        f"Unknown retry strategy {self.strategy!r}",
                        details={"strategy": repr(self.strategy)},
                    ) from exc
        if not isinstance(strategy, RetryStrategy):
            raise ExecutionValidationError(
                "strategy must be a RetryStrategy",
                details={"value_type": type(strategy).__name__},
            )
        object.__setattr__(self, "strategy", strategy)

        base_delay = _coerce_finite_float(
            self.base_delay, field_name="base_delay", minimum=0.0
        )
        max_delay = _coerce_finite_float(
            self.max_delay, field_name="max_delay", minimum=0.0
        )
        multiplier = _coerce_finite_float(
            self.multiplier, field_name="multiplier", minimum=1.0
        )
        max_attempts = _coerce_positive_int(self.max_attempts, field_name="max_attempts")
        max_elapsed = (
            None
            if self.max_elapsed is None
            else _coerce_finite_float(
                self.max_elapsed, field_name="max_elapsed", minimum=0.0
            )
        )
        object.__setattr__(self, "base_delay", base_delay)
        object.__setattr__(self, "max_delay", max_delay)
        object.__setattr__(self, "multiplier", multiplier)
        object.__setattr__(self, "max_attempts", max_attempts)
        object.__setattr__(self, "max_elapsed", max_elapsed)

        object.__setattr__(
            self,
            "retryable_exception_types",
            _coerce_string_set(
                self.retryable_exception_types,
                field_name="retryable_exception_types",
            ),
        )
        object.__setattr__(
            self,
            "non_retryable_exception_types",
            _coerce_string_set(
                self.non_retryable_exception_types,
                field_name="non_retryable_exception_types",
            ),
        )
        object.__setattr__(
            self,
            "retryable_error_codes",
            _coerce_string_set(
                self.retryable_error_codes, field_name="retryable_error_codes"
            ),
        )
        object.__setattr__(
            self,
            "non_retryable_error_codes",
            _coerce_string_set(
                self.non_retryable_error_codes,
                field_name="non_retryable_error_codes",
            ),
        )
        object.__setattr__(
            self,
            "retryable_status_codes",
            _coerce_status_codes(
                self.retryable_status_codes, field_name="retryable_status_codes"
            ),
        )
        object.__setattr__(
            self,
            "retryable_status_ranges",
            _coerce_status_ranges(
                self.retryable_status_ranges, field_name="retryable_status_ranges"
            ),
        )
        object.__setattr__(
            self,
            "non_retryable_status_codes",
            _coerce_status_codes(
                self.non_retryable_status_codes,
                field_name="non_retryable_status_codes",
            ),
        )
        object.__setattr__(
            self,
            "non_retryable_status_ranges",
            _coerce_status_ranges(
                self.non_retryable_status_ranges,
                field_name="non_retryable_status_ranges",
            ),
        )
        if not isinstance(self.retry_unknown, bool):
            raise ExecutionValidationError("retry_unknown must be a boolean")

    def _exponential_cap(self, exponent: int) -> float:
        if self.base_delay == 0.0 or self.max_delay == 0.0:
            return 0.0
        try:
            value = self.base_delay * (self.multiplier**exponent)
        except OverflowError:
            return self.max_delay
        if not math.isfinite(value):
            return self.max_delay
        return min(self.max_delay, value)

    def _strategy_delay(self, attempt: int, rng: RandomSource | None) -> float:
        if self.strategy is RetryStrategy.FIXED:
            return min(self.max_delay, self.base_delay)
        if self.strategy is RetryStrategy.LINEAR:
            try:
                value = self.base_delay * attempt
            except OverflowError:
                return self.max_delay
            if not math.isfinite(value):
                return self.max_delay
            return min(self.max_delay, value)
        if self.strategy is RetryStrategy.EXPONENTIAL:
            return self._exponential_cap(attempt - 1)
        if self.strategy is RetryStrategy.EXPONENTIAL_FULL_JITTER:
            cap = self._exponential_cap(attempt - 1)
            return _uniform(rng, 0.0, cap)
        # DECORRELATED_JITTER: first retry equals base; later retries sample
        # between base and three times the nominal previous delay.
        if attempt <= 1:
            return min(self.max_delay, self.base_delay)
        previous = self._exponential_cap(attempt - 2)
        lower = min(self.base_delay, self.max_delay)
        upper = min(self.max_delay, max(lower, previous * 3.0))
        return _uniform(rng, lower, upper)

    def next_delay(
        self,
        attempt: int,
        elapsed: float = 0.0,
        rng: RandomSource | None = None,
        *,
        retry_after: object = None,
        now: datetime | None = None,
    ) -> float:
        """Return the delay in seconds before the next retry.

        The returned delay is always within ``[0, max_delay]`` and is truncated
        to the remaining ``max_elapsed`` budget. A Retry-After hint is parsed
        (numeric seconds or HTTP-date) and used as a floor before caps apply.
        """

        normalized_attempt = _coerce_positive_int(attempt, field_name="attempt")
        elapsed_seconds = _coerce_finite_float(
            elapsed, field_name="elapsed", minimum=0.0
        )
        delay = self._strategy_delay(normalized_attempt, rng)
        delay = min(self.max_delay, max(0.0, delay))

        hint = parse_retry_after(retry_after, now=now) if retry_after is not None else None
        if hint is None and retry_after is not None:
            hint = extract_retry_after(retry_after, now=now)
        if hint is not None:
            delay = min(self.max_delay, max(delay, hint))

        if self.max_elapsed is not None:
            remaining = self.max_elapsed - elapsed_seconds
            if remaining <= 0.0:
                return 0.0
            delay = min(delay, remaining)
        return max(0.0, delay)

    def classify_error(
        self,
        error: object,
        *,
        now: datetime | None = None,
    ) -> ErrorClassification:
        """Classify *error* as retryable or non-retryable.

        Classification checks the exception MRO type names, error codes, and
        HTTP-like status codes/ranges. Every non-retryable denylist check runs
        before allowlist checks, so a denylist match always wins.
        """

        type_names = _exception_type_names(error)
        error_type = type_names[0] if type_names else ""
        error_code = _extract_error_code(error)
        status_code = _extract_status_code(error)
        retry_after = extract_retry_after(error, now=now)
        common = {
            "error_type": error_type,
            "error_code": error_code,
            "status_code": status_code,
            "retry_after": retry_after,
        }

        if any(name in self.non_retryable_exception_types for name in type_names):
            return ErrorClassification(
                retryable=False,
                reason="non_retryable_exception_type",
                **common,
            )
        if error_code is not None and _code_matches(
            error_code, self.non_retryable_error_codes
        ):
            return ErrorClassification(
                retryable=False,
                reason="non_retryable_error_code",
                **common,
            )
        if status_code is not None and _status_matches(
            status_code,
            self.non_retryable_status_codes,
            self.non_retryable_status_ranges,
        ):
            return ErrorClassification(
                retryable=False,
                reason="non_retryable_status",
                **common,
            )

        if any(name in self.retryable_exception_types for name in type_names):
            return ErrorClassification(
                retryable=True,
                reason="retryable_exception_type",
                **common,
            )
        if error_code is not None and _code_matches(
            error_code, self.retryable_error_codes
        ):
            return ErrorClassification(
                retryable=True,
                reason="retryable_error_code",
                **common,
            )
        if status_code is not None and _status_matches(
            status_code,
            self.retryable_status_codes,
            self.retryable_status_ranges,
        ):
            return ErrorClassification(
                retryable=True,
                reason="retryable_status",
                **common,
            )
        if self.retry_unknown:
            return ErrorClassification(
                retryable=True,
                reason="retry_unknown",
                **common,
            )
        return ErrorClassification(
            retryable=False,
            reason="unclassified_error",
            **common,
        )

    def is_retryable(self, error: object, *, now: datetime | None = None) -> bool:
        """Return whether *error* is retryable under this policy."""

        return self.classify_error(error, now=now).retryable

    def should_retry(
        self,
        attempt: int,
        elapsed: float,
        error: object,
        *,
        rng: RandomSource | None = None,
        now: datetime | None = None,
    ) -> RetryDecision:
        """Decide whether a failed attempt should be retried.

        The check order is: attempt budget, elapsed budget, error
        classification, then computed delay against the remaining elapsed
        budget. The returned :class:`RetryDecision` always includes a stable
        machine-readable reason.
        """

        normalized_attempt = _coerce_positive_int(attempt, field_name="attempt")
        elapsed_seconds = _coerce_finite_float(
            elapsed, field_name="elapsed", minimum=0.0
        )
        classification = self.classify_error(error, now=now)
        common: dict[str, Any] = {
            "attempt": normalized_attempt,
            "elapsed": elapsed_seconds,
            "classification": classification,
            "retry_after": classification.retry_after,
        }

        if normalized_attempt >= self.max_attempts:
            return RetryDecision(
                retry=False,
                reason="max_attempts_exhausted",
                **common,
            )
        if self.max_elapsed is not None and elapsed_seconds >= self.max_elapsed:
            return RetryDecision(
                retry=False,
                reason="max_elapsed_exceeded",
                **common,
            )
        if not classification.retryable:
            return RetryDecision(
                retry=False,
                reason=classification.reason,
                **common,
            )

        delay = self.next_delay(
            normalized_attempt,
            0.0,
            rng,
            retry_after=classification.retry_after,
            now=now,
        )
        if self.max_elapsed is not None:
            remaining = self.max_elapsed - elapsed_seconds
            if remaining <= 0.0 or (delay > 0.0 and delay >= remaining):
                return RetryDecision(
                    retry=False,
                    reason="max_elapsed_exceeded",
                    **common,
                )
        return RetryDecision(
            retry=True,
            reason=classification.reason,
            delay=delay,
            **common,
        )

    def retry_after_hint(
        self,
        error: object,
        *,
        now: datetime | None = None,
    ) -> float | None:
        """Return the parsed Retry-After hint carried by *error*, if any."""

        return extract_retry_after(error, now=now)


@dataclass(frozen=True, slots=True)
class RetryBudgetStats:
    """Immutable snapshot of :class:`RetryBudget` counters."""

    name: str
    tokens: float
    capacity: float
    window_seconds: float
    min_retries_per_window: float
    percent_can_retry: float
    withdrawals: int
    denials: int
    successes: int
    deposited_tokens: float
    refilled_tokens: float

    @property
    def available_tokens(self) -> float:
        """Alias for :attr:`tokens`."""

        return self.tokens

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "name": self.name,
            "tokens": self.tokens,
            "capacity": self.capacity,
            "window_seconds": self.window_seconds,
            "min_retries_per_window": self.min_retries_per_window,
            "percent_can_retry": self.percent_can_retry,
            "withdrawals": self.withdrawals,
            "denials": self.denials,
            "successes": self.successes,
            "deposited_tokens": self.deposited_tokens,
            "refilled_tokens": self.refilled_tokens,
        }


class RetryBudget:
    """Thread-safe token-bucket retry budget.

    A minimum number of retries is replenished continuously over each
    ``window_seconds`` window, and successful calls deposit
    ``percent_can_retry`` tokens each. A retry costs one token. This mirrors
    Finagle's minimum-retry-rate plus percent-of-successes budget while
    remaining simple to reason about and deterministic with an injected clock.
    """

    def __init__(
        self,
        min_retries_per_window: float = 10.0,
        window_seconds: float = 10.0,
        percent_can_retry: float = 0.2,
        *,
        max_tokens: float | None = None,
        clock: MonotonicClockLike = None,
        name: str = "default",
    ) -> None:
        self._name = _validate_nonempty_text(name, field_name="name")
        self._min_retries = _coerce_finite_float(
            min_retries_per_window,
            field_name="min_retries_per_window",
            minimum=0.0,
        )
        self._window_seconds = _coerce_finite_float(
            window_seconds,
            field_name="window_seconds",
            minimum=0.0,
            exclusive_minimum=True,
        )
        self._percent = _coerce_finite_float(
            percent_can_retry,
            field_name="percent_can_retry",
            minimum=0.0,
        )
        if self._percent > 1.0:
            raise ExecutionValidationError(
                "percent_can_retry must be between 0 and 1",
                details={"value": self._percent},
            )
        default_capacity = max(self._min_retries * 2.0, self._min_retries + 1.0)
        if max_tokens is None:
            capacity = default_capacity
        else:
            capacity = _coerce_finite_float(
                max_tokens, field_name="max_tokens", minimum=self._min_retries
            )
        self._capacity = capacity
        self._clock = _resolve_monotonic_clock(clock)
        self._lock = threading.Lock()
        self._tokens = min(self._min_retries, self._capacity)
        self._last_refill = self._clock()
        self._withdrawals = 0
        self._denials = 0
        self._successes = 0
        self._deposited_tokens = 0.0
        self._refilled_tokens = 0.0

    @property
    def name(self) -> str:
        """Budget name used in metrics and diagnostics."""

        return self._name

    def _refill_locked(self, now: float) -> None:
        elapsed = now - self._last_refill
        if elapsed < 0.0:
            self._last_refill = now
            return
        self._last_refill = now
        if elapsed == 0.0 or self._min_retries == 0.0:
            return
        rate = self._min_retries / self._window_seconds
        added = min(self._capacity - self._tokens, elapsed * rate)
        if added > 0.0:
            self._tokens += added
            self._refilled_tokens += added

    def deposit(self, count: int = 1) -> float:
        """Record *count* successes and deposit earned retry tokens.

        Returns the number of tokens actually deposited after the capacity cap.
        """

        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ExecutionValidationError(
                "count must be a non-negative integer",
                details={"value_type": type(count).__name__},
            )
        now = self._clock()
        with self._lock:
            self._refill_locked(now)
            added = min(self._capacity - self._tokens, count * self._percent)
            if added < 0.0:
                added = 0.0
            self._tokens += added
            self._deposited_tokens += added
            self._successes += count
            return added

    def record_success(self, count: int = 1) -> float:
        """Alias for :meth:`deposit`."""

        return self.deposit(count)

    def try_withdraw(self, cost: float = 1.0) -> bool:
        """Attempt to withdraw tokens for a retry."""

        normalized_cost = _coerce_finite_float(
            cost, field_name="cost", minimum=0.0, exclusive_minimum=True
        )
        now = self._clock()
        with self._lock:
            self._refill_locked(now)
            if self._tokens + 1e-9 >= normalized_cost:
                self._tokens = max(0.0, self._tokens - normalized_cost)
                self._withdrawals += 1
                return True
            self._denials += 1
            return False

    def try_acquire(self, cost: float = 1.0) -> bool:
        """Alias for :meth:`try_withdraw`."""

        return self.try_withdraw(cost)

    def withdraw(self, cost: float = 1.0) -> bool:
        """Alias for :meth:`try_withdraw`."""

        return self.try_withdraw(cost)

    def reset(self) -> None:
        """Restore the initial token count and clear counters."""

        now = self._clock()
        with self._lock:
            self._tokens = min(self._min_retries, self._capacity)
            self._last_refill = now
            self._withdrawals = 0
            self._denials = 0
            self._successes = 0
            self._deposited_tokens = 0.0
            self._refilled_tokens = 0.0

    def stats(self) -> RetryBudgetStats:
        """Return a thread-safe snapshot after applying pending refill."""

        now = self._clock()
        with self._lock:
            self._refill_locked(now)
            return RetryBudgetStats(
                name=self._name,
                tokens=self._tokens,
                capacity=self._capacity,
                window_seconds=self._window_seconds,
                min_retries_per_window=self._min_retries,
                percent_can_retry=self._percent,
                withdrawals=self._withdrawals,
                denials=self._denials,
                successes=self._successes,
                deposited_tokens=self._deposited_tokens,
                refilled_tokens=self._refilled_tokens,
            )

    @property
    def tokens(self) -> float:
        """Current available token count."""

        return self.stats().tokens


@dataclass(frozen=True, slots=True)
class CircuitStateChange:
    """Record of a circuit breaker state transition."""

    previous: CircuitState
    current: CircuitState
    timestamp: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "previous": str(self.previous),
            "current": str(self.current),
            "timestamp": self.timestamp,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class CircuitBreakerMetrics:
    """Immutable snapshot of circuit breaker state and counters."""

    name: str
    state: CircuitState
    failure_threshold: int
    rolling_window: float
    reset_timeout: float
    half_open_max_calls: int
    success_threshold: int
    failure_rate_threshold: float | None
    minimum_calls: int
    calls_in_window: int
    successes_in_window: int
    failures_in_window: int
    failure_rate: float
    total_successes: int
    total_failures: int
    total_rejected: int
    total_ignored: int
    half_open_in_flight: int
    half_open_successes: int
    state_changes: int
    last_transition_at: float | None
    retry_after_seconds: float
    callback_errors: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "name": self.name,
            "state": str(self.state),
            "failure_threshold": self.failure_threshold,
            "rolling_window": self.rolling_window,
            "reset_timeout": self.reset_timeout,
            "half_open_max_calls": self.half_open_max_calls,
            "success_threshold": self.success_threshold,
            "failure_rate_threshold": self.failure_rate_threshold,
            "minimum_calls": self.minimum_calls,
            "calls_in_window": self.calls_in_window,
            "successes_in_window": self.successes_in_window,
            "failures_in_window": self.failures_in_window,
            "failure_rate": self.failure_rate,
            "total_successes": self.total_successes,
            "total_failures": self.total_failures,
            "total_rejected": self.total_rejected,
            "total_ignored": self.total_ignored,
            "half_open_in_flight": self.half_open_in_flight,
            "half_open_successes": self.half_open_successes,
            "state_changes": self.state_changes,
            "last_transition_at": self.last_transition_at,
            "retry_after_seconds": self.retry_after_seconds,
            "callback_errors": self.callback_errors,
        }


def _invoke_state_callback(
    callback: StateChangeCallback,
    change: CircuitStateChange,
) -> None:
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        callback(change.previous, change.current)
        return
    parameters = list(signature.parameters.values())
    if any(param.kind is inspect.Parameter.VAR_POSITIONAL for param in parameters):
        callback(change.previous, change.current)
        return
    positional = [
        param
        for param in parameters
        if param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if not positional:
        callback()
    elif len(positional) == 1:
        callback(change)
    else:
        callback(change.previous, change.current)


class CircuitBreaker:
    """Thread-safe rolling-window circuit breaker.

    The breaker starts ``CLOSED``. Once failures in the rolling window reach
    ``failure_threshold`` (or optionally ``failure_rate_threshold`` with at
    least ``minimum_calls``), it transitions to ``OPEN``. After
    ``reset_timeout`` elapses, ``allow`` advances it to ``HALF_OPEN`` and
    grants up to ``half_open_max_calls`` probe permits. A failure while
    half-open reopens immediately; ``success_threshold`` successful probes
    close the circuit and clear the rolling window.
    """

    def __init__(
        self,
        name: str = "default",
        *,
        failure_threshold: int = 5,
        rolling_window: float = 60.0,
        reset_timeout: float = 30.0,
        half_open_max_calls: int = 1,
        success_threshold: int = 1,
        failure_rate_threshold: float | None = None,
        minimum_calls: int = 1,
        clock: MonotonicClockLike = None,
        is_failure: Callable[[BaseException], bool] | None = None,
        state_change_callbacks: Iterable[StateChangeCallback] | None = None,
    ) -> None:
        self._name = _validate_nonempty_text(name, field_name="name")
        self._failure_threshold = _coerce_positive_int(
            failure_threshold, field_name="failure_threshold"
        )
        self._rolling_window = _coerce_finite_float(
            rolling_window,
            field_name="rolling_window",
            minimum=0.0,
            exclusive_minimum=True,
        )
        self._reset_timeout = _coerce_finite_float(
            reset_timeout, field_name="reset_timeout", minimum=0.0
        )
        self._half_open_max_calls = _coerce_positive_int(
            half_open_max_calls, field_name="half_open_max_calls"
        )
        self._success_threshold = _coerce_positive_int(
            success_threshold, field_name="success_threshold"
        )
        if failure_rate_threshold is None:
            self._failure_rate_threshold: float | None = None
        else:
            rate = _coerce_finite_float(
                failure_rate_threshold,
                field_name="failure_rate_threshold",
                minimum=0.0,
                exclusive_minimum=True,
            )
            if rate > 1.0:
                raise ExecutionValidationError(
                    "failure_rate_threshold must be between 0 and 1",
                    details={"value": rate},
                )
            self._failure_rate_threshold = rate
        self._minimum_calls = _coerce_positive_int(
            minimum_calls, field_name="minimum_calls"
        )
        self._clock = _resolve_monotonic_clock(clock)
        if is_failure is not None and not callable(is_failure):
            raise ExecutionValidationError("is_failure must be callable or None")
        self._is_failure = is_failure
        self._lock = threading.RLock()
        self._state = CircuitState.CLOSED
        self._events: deque[tuple[float, bool]] = deque()
        self._opened_at: float | None = None
        self._half_open_in_flight = 0
        self._half_open_successes = 0
        self._total_successes = 0
        self._total_failures = 0
        self._total_rejected = 0
        self._total_ignored = 0
        self._state_changes = 0
        self._last_transition_at: float | None = None
        self._callback_errors = 0
        self._callbacks: list[StateChangeCallback] = []
        if state_change_callbacks is not None:
            for callback in state_change_callbacks:
                if not callable(callback):
                    raise ExecutionValidationError(
                        "state_change_callbacks must contain callables"
                    )
                self._callbacks.append(callback)

    @property
    def name(self) -> str:
        """Circuit name used in metrics and errors."""

        return self._name

    @property
    def state(self) -> CircuitState:
        """Current circuit state, refreshing an elapsed open timeout."""

        changes: list[CircuitStateChange] = []
        with self._lock:
            now = self._clock()
            self._refresh_state_locked(now, changes)
            current = self._state
        self._notify_state_changes(changes)
        return current

    @property
    def is_closed(self) -> bool:
        """Return whether the circuit is closed."""

        return self.state is CircuitState.CLOSED

    @property
    def is_open(self) -> bool:
        """Return whether the circuit is open."""

        return self.state is CircuitState.OPEN

    @property
    def is_half_open(self) -> bool:
        """Return whether the circuit is half-open."""

        return self.state is CircuitState.HALF_OPEN

    def _transition_locked(
        self,
        new_state: CircuitState,
        now: float,
        reason: str,
    ) -> CircuitStateChange | None:
        previous = self._state
        if previous is new_state:
            return None
        self._state = new_state
        self._state_changes += 1
        self._last_transition_at = now
        if new_state is CircuitState.OPEN:
            self._opened_at = now
            self._half_open_in_flight = 0
            self._half_open_successes = 0
        elif new_state is CircuitState.HALF_OPEN:
            self._half_open_in_flight = 0
            self._half_open_successes = 0
        else:
            self._opened_at = None
            self._half_open_in_flight = 0
            self._half_open_successes = 0
            self._events.clear()
        return CircuitStateChange(
            previous=previous,
            current=new_state,
            timestamp=now,
            reason=reason,
        )

    def _refresh_state_locked(
        self,
        now: float,
        changes: list[CircuitStateChange],
    ) -> None:
        if self._state is not CircuitState.OPEN or self._opened_at is None:
            return
        if now - self._opened_at >= self._reset_timeout:
            change = self._transition_locked(
                CircuitState.HALF_OPEN,
                now,
                "reset_timeout_elapsed",
            )
            if change is not None:
                changes.append(change)

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._rolling_window
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    def _window_counts_locked(self, now: float) -> tuple[int, int]:
        self._prune_locked(now)
        successes = sum(1 for _, succeeded in self._events if succeeded)
        failures = len(self._events) - successes
        return successes, failures

    def _maybe_open_locked(
        self,
        now: float,
        changes: list[CircuitStateChange],
    ) -> None:
        successes, failures = self._window_counts_locked(now)
        calls = successes + failures
        count_exceeded = failures >= self._failure_threshold
        rate_exceeded = False
        if (
            self._failure_rate_threshold is not None
            and calls >= self._minimum_calls
            and calls > 0
        ):
            rate_exceeded = (failures / calls) >= self._failure_rate_threshold
        if not count_exceeded and not rate_exceeded:
            return
        reason = "failure_threshold" if count_exceeded else "failure_rate_threshold"
        change = self._transition_locked(CircuitState.OPEN, now, reason)
        if change is not None:
            changes.append(change)

    def _retry_after_locked(self, now: float) -> float:
        if self._state is not CircuitState.OPEN or self._opened_at is None:
            return 0.0
        return max(0.0, self._reset_timeout - (now - self._opened_at))

    def _allow_locked(
        self,
        now: float,
        changes: list[CircuitStateChange],
    ) -> tuple[bool, CircuitState, float]:
        self._refresh_state_locked(now, changes)
        if self._state is CircuitState.CLOSED:
            return True, self._state, 0.0
        if self._state is CircuitState.OPEN:
            self._total_rejected += 1
            return False, self._state, self._retry_after_locked(now)
        if self._half_open_in_flight < self._half_open_max_calls:
            self._half_open_in_flight += 1
            return True, self._state, 0.0
        self._total_rejected += 1
        return False, self._state, 0.0

    def allow(self) -> bool:
        """Return whether one call may proceed, consuming a half-open permit."""

        changes: list[CircuitStateChange] = []
        with self._lock:
            now = self._clock()
            allowed, _, _ = self._allow_locked(now, changes)
        self._notify_state_changes(changes)
        return allowed

    def retry_after(self) -> float:
        """Seconds until an open circuit may admit a half-open probe."""

        changes: list[CircuitStateChange] = []
        with self._lock:
            now = self._clock()
            self._refresh_state_locked(now, changes)
            value = self._retry_after_locked(now)
        self._notify_state_changes(changes)
        return value

    def record_success(self) -> None:
        """Record a successful call and possibly close a half-open circuit."""

        changes: list[CircuitStateChange] = []
        with self._lock:
            now = self._clock()
            self._refresh_state_locked(now, changes)
            if self._state is CircuitState.CLOSED:
                self._prune_locked(now)
                self._events.append((now, True))
                self._total_successes += 1
            elif self._state is CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                self._half_open_successes += 1
                self._total_successes += 1
                if self._half_open_successes >= self._success_threshold:
                    change = self._transition_locked(
                        CircuitState.CLOSED,
                        now,
                        "success_threshold_met",
                    )
                    if change is not None:
                        changes.append(change)
            else:
                self._total_ignored += 1
        self._notify_state_changes(changes)

    def record_failure(self) -> None:
        """Record a failed call and possibly open the circuit."""

        changes: list[CircuitStateChange] = []
        with self._lock:
            now = self._clock()
            self._refresh_state_locked(now, changes)
            if self._state is CircuitState.CLOSED:
                self._prune_locked(now)
                self._events.append((now, False))
                self._total_failures += 1
                self._maybe_open_locked(now, changes)
            elif self._state is CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                self._half_open_successes = 0
                self._total_failures += 1
                change = self._transition_locked(
                    CircuitState.OPEN,
                    now,
                    "half_open_failure",
                )
                if change is not None:
                    changes.append(change)
            else:
                self._total_ignored += 1
        self._notify_state_changes(changes)

    def call(self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Execute *func* through the breaker.

        Raises :class:`CircuitOpenError` with ``retry_after`` when the circuit
        rejects the call. Exceptions raised by *func* are recorded as
        failures (or successes when ``is_failure`` returns ``False``) and then
        re-raised unchanged.
        """

        if not callable(func):
            raise ExecutionValidationError("func must be callable")
        changes: list[CircuitStateChange] = []
        with self._lock:
            now = self._clock()
            allowed, state, retry_after = self._allow_locked(now, changes)
        self._notify_state_changes(changes)
        if not allowed:
            raise CircuitOpenError(
                self._name,
                retry_after=retry_after,
                state=state,
            )
        try:
            result = func(*args, **kwargs)
        except Exception as exc:
            if self._is_failure is None or self._is_failure(exc):
                self.record_failure()
            else:
                self.record_success()
            raise
        self.record_success()
        return result

    def trip(self, reason: str = "manual_trip") -> None:
        """Force the circuit open immediately."""

        changes: list[CircuitStateChange] = []
        with self._lock:
            now = self._clock()
            change = self._transition_locked(CircuitState.OPEN, now, reason)
            if change is not None:
                changes.append(change)
        self._notify_state_changes(changes)

    def reset(self) -> None:
        """Force the circuit closed and clear rolling-window state."""

        changes: list[CircuitStateChange] = []
        with self._lock:
            now = self._clock()
            self._events.clear()
            self._half_open_in_flight = 0
            self._half_open_successes = 0
            self._opened_at = None
            if self._state is not CircuitState.CLOSED:
                change = self._transition_locked(
                    CircuitState.CLOSED,
                    now,
                    "manual_reset",
                )
                if change is not None:
                    changes.append(change)
        self._notify_state_changes(changes)

    def add_state_change_callback(self, callback: StateChangeCallback) -> None:
        """Register a callback invoked after state transitions.

        Two-argument callbacks receive ``(previous, current)``. One-argument
        callbacks receive the :class:`CircuitStateChange` event directly.
        """

        if not callable(callback):
            raise ExecutionValidationError("callback must be callable")
        with self._lock:
            self._callbacks.append(callback)

    def remove_state_change_callback(self, callback: StateChangeCallback) -> bool:
        """Remove *callback* and return whether it was registered."""

        with self._lock:
            try:
                self._callbacks.remove(callback)
            except ValueError:
                return False
            return True

    def clear_state_change_callbacks(self) -> None:
        """Remove all state-change callbacks."""

        with self._lock:
            self._callbacks.clear()

    def _notify_state_changes(self, changes: Sequence[CircuitStateChange]) -> None:
        if not changes:
            return
        with self._lock:
            callbacks = tuple(self._callbacks)
        for change in changes:
            for callback in callbacks:
                try:
                    _invoke_state_callback(callback, change)
                except Exception:
                    with self._lock:
                        self._callback_errors += 1

    def snapshot(self) -> CircuitBreakerMetrics:
        """Return a thread-safe metrics snapshot."""

        changes: list[CircuitStateChange] = []
        with self._lock:
            now = self._clock()
            self._refresh_state_locked(now, changes)
            successes, failures = self._window_counts_locked(now)
            calls = successes + failures
            metrics = CircuitBreakerMetrics(
                name=self._name,
                state=self._state,
                failure_threshold=self._failure_threshold,
                rolling_window=self._rolling_window,
                reset_timeout=self._reset_timeout,
                half_open_max_calls=self._half_open_max_calls,
                success_threshold=self._success_threshold,
                failure_rate_threshold=self._failure_rate_threshold,
                minimum_calls=self._minimum_calls,
                calls_in_window=calls,
                successes_in_window=successes,
                failures_in_window=failures,
                failure_rate=(failures / calls) if calls else 0.0,
                total_successes=self._total_successes,
                total_failures=self._total_failures,
                total_rejected=self._total_rejected,
                total_ignored=self._total_ignored,
                half_open_in_flight=self._half_open_in_flight,
                half_open_successes=self._half_open_successes,
                state_changes=self._state_changes,
                last_transition_at=self._last_transition_at,
                retry_after_seconds=self._retry_after_locked(now),
                callback_errors=self._callback_errors,
            )
        self._notify_state_changes(changes)
        return metrics

    def metrics(self) -> CircuitBreakerMetrics:
        """Alias for :meth:`snapshot`."""

        return self.snapshot()

    def stats(self) -> CircuitBreakerMetrics:
        """Alias for :meth:`snapshot`."""

        return self.snapshot()


@dataclass(frozen=True, slots=True)
class BulkheadStats:
    """Immutable snapshot of bulkhead occupancy and rejection counters."""

    name: str
    capacity: int
    in_use: int
    available: int
    waiters: int
    max_queue: int | None
    queue_timeout: float
    accepted: int
    released: int
    rejected: int
    rejected_timeout: int
    rejected_queue_full: int
    peak_in_use: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "name": self.name,
            "capacity": self.capacity,
            "in_use": self.in_use,
            "available": self.available,
            "waiters": self.waiters,
            "max_queue": self.max_queue,
            "queue_timeout": self.queue_timeout,
            "accepted": self.accepted,
            "released": self.released,
            "rejected": self.rejected,
            "rejected_timeout": self.rejected_timeout,
            "rejected_queue_full": self.rejected_queue_full,
            "peak_in_use": self.peak_in_use,
        }


class Bulkhead:
    """Thread-safe semaphore limiting concurrent work with queue timeouts.

    ``acquire`` admits immediately when a slot is free, otherwise waits up to
    ``queue_timeout`` (or a caller override). ``max_queue`` bounds the number
    of waiting callers; arrivals beyond that bound are rejected immediately
    with ``reason='queue_full'``. ``execute`` and ``slot`` convert rejections
    into :class:`BulkheadRejectedError`.
    """

    def __init__(
        self,
        capacity: int = 10,
        *,
        queue_timeout: float = 1.0,
        max_queue: int | None = None,
        name: str = "default",
    ) -> None:
        self._name = _validate_nonempty_text(name, field_name="name")
        self._capacity = _coerce_positive_int(capacity, field_name="capacity")
        self._queue_timeout = _coerce_finite_float(
            queue_timeout, field_name="queue_timeout", minimum=0.0
        )
        if max_queue is not None:
            if isinstance(max_queue, bool) or not isinstance(max_queue, int) or max_queue < 0:
                raise ExecutionValidationError(
                    "max_queue must be a non-negative integer or None",
                    details={"value_type": type(max_queue).__name__},
                )
        self._max_queue = max_queue
        self._condition = threading.Condition(threading.Lock())
        self._in_use = 0
        self._waiters = 0
        self._accepted = 0
        self._released = 0
        self._rejected = 0
        self._rejected_timeout = 0
        self._rejected_queue_full = 0
        self._peak_in_use = 0

    @property
    def name(self) -> str:
        """Bulkhead name used in metrics and errors."""

        return self._name

    @property
    def capacity(self) -> int:
        """Maximum concurrent slots."""

        return self._capacity

    def _take_slot_locked(self) -> None:
        self._in_use += 1
        self._accepted += 1
        if self._in_use > self._peak_in_use:
            self._peak_in_use = self._in_use

    def _acquire_with_reason(self, timeout: float | None) -> tuple[bool, str | None]:
        wait_for = (
            self._queue_timeout
            if timeout is None
            else _coerce_finite_float(timeout, field_name="timeout", minimum=0.0)
        )
        with self._condition:
            if self._in_use < self._capacity:
                self._take_slot_locked()
                return True, None
            if self._max_queue is not None and self._waiters >= self._max_queue:
                self._rejected += 1
                self._rejected_queue_full += 1
                return False, "queue_full"
            if wait_for <= 0.0:
                self._rejected += 1
                self._rejected_timeout += 1
                return False, "timeout"

            deadline = time.monotonic() + wait_for
            self._waiters += 1
            try:
                while self._in_use >= self._capacity:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        self._rejected += 1
                        self._rejected_timeout += 1
                        return False, "timeout"
                    self._condition.wait(remaining)
                self._take_slot_locked()
                return True, None
            finally:
                self._waiters -= 1

    def acquire(self, timeout: float | None = None) -> bool:
        """Acquire a slot, waiting up to *timeout* seconds."""

        acquired, _ = self._acquire_with_reason(timeout)
        return acquired

    def try_acquire(self) -> bool:
        """Attempt to acquire a slot without waiting."""

        return self.acquire(timeout=0.0)

    def release(self) -> None:
        """Release one acquired slot and wake waiters."""

        with self._condition:
            if self._in_use <= 0:
                raise BulkheadStateError(
                    f"Bulkhead {self._name!r} released a slot that was not acquired"
                )
            self._in_use -= 1
            self._released += 1
            self._condition.notify_all()

    def execute(
        self,
        func: Callable[..., T],
        *args: Any,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> T:
        """Run ``func(*args, **kwargs)`` while holding a bulkhead slot."""

        if not callable(func):
            raise ExecutionValidationError("func must be callable")
        acquired, reason = self._acquire_with_reason(timeout)
        if not acquired:
            raise BulkheadRejectedError(
                self._name,
                reason=reason or "timeout",
                queue_timeout=self._queue_timeout,
                retry_after=self._queue_timeout,
            )
        try:
            return func(*args, **kwargs)
        finally:
            self.release()

    @contextmanager
    def slot(self, timeout: float | None = None) -> Iterator[None]:
        """Context manager acquiring a slot and releasing it on exit."""

        acquired, reason = self._acquire_with_reason(timeout)
        if not acquired:
            raise BulkheadRejectedError(
                self._name,
                reason=reason or "timeout",
                queue_timeout=self._queue_timeout,
                retry_after=self._queue_timeout,
            )
        try:
            yield
        finally:
            self.release()

    def __enter__(self) -> Bulkhead:
        acquired, reason = self._acquire_with_reason(None)
        if not acquired:
            raise BulkheadRejectedError(
                self._name,
                reason=reason or "timeout",
                queue_timeout=self._queue_timeout,
                retry_after=self._queue_timeout,
            )
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.release()

    def stats(self) -> BulkheadStats:
        """Return a thread-safe metrics snapshot."""

        with self._condition:
            return BulkheadStats(
                name=self._name,
                capacity=self._capacity,
                in_use=self._in_use,
                available=max(0, self._capacity - self._in_use),
                waiters=self._waiters,
                max_queue=self._max_queue,
                queue_timeout=self._queue_timeout,
                accepted=self._accepted,
                released=self._released,
                rejected=self._rejected,
                rejected_timeout=self._rejected_timeout,
                rejected_queue_full=self._rejected_queue_full,
                peak_in_use=self._peak_in_use,
            )

    def snapshot(self) -> BulkheadStats:
        """Alias for :meth:`stats`."""

        return self.stats()

    @property
    def in_use(self) -> int:
        """Current number of acquired slots."""

        return self.stats().in_use

    @property
    def available(self) -> int:
        """Current number of immediately available slots."""

        return self.stats().available


@dataclass(frozen=True, slots=True)
class TimeoutPolicy:
    """Derive bounded per-attempt deadlines from an overall deadline.

    The per-attempt deadline is ``min(now + per_attempt_timeout,
    overall_deadline)`` (with optional safety margin and minimum viable
    timeout). ``overall_deadline`` may be passed directly or derived from
    ``overall_timeout`` plus an optional ``started_at``. ``None`` means no
    viable attempt should be started (for example because the overall deadline
    has already expired).
    """

    per_attempt_timeout: Duration | None = None
    overall_timeout: Duration | None = None
    safety_margin: float = 0.0
    min_timeout: float = 0.0
    overall_deadline: datetime | None = None
    clock: DatetimeClockLike = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.per_attempt_timeout is not None:
            value = _coerce_duration_seconds(
                self.per_attempt_timeout,
                field_name="per_attempt_timeout",
                minimum=0.0,
            )
            object.__setattr__(self, "per_attempt_timeout", value)
        if self.overall_timeout is not None:
            value = _coerce_duration_seconds(
                self.overall_timeout,
                field_name="overall_timeout",
                minimum=0.0,
            )
            object.__setattr__(self, "overall_timeout", value)
        margin = _coerce_finite_float(
            self.safety_margin, field_name="safety_margin", minimum=0.0
        )
        minimum = _coerce_finite_float(
            self.min_timeout, field_name="min_timeout", minimum=0.0
        )
        object.__setattr__(self, "safety_margin", margin)
        object.__setattr__(self, "min_timeout", minimum)
        if self.overall_deadline is not None:
            object.__setattr__(
                self,
                "overall_deadline",
                _normalize_datetime(self.overall_deadline, field_name="overall_deadline"),
            )
        _resolve_datetime_clock(self.clock)

    def _now(self, now: datetime | None) -> datetime:
        if now is not None:
            return _normalize_datetime(now, field_name="now")
        return _resolve_datetime_clock(self.clock)()

    def resolve_overall_deadline(
        self,
        overall_deadline: datetime | None = None,
        *,
        now: datetime | None = None,
        started_at: datetime | None = None,
    ) -> datetime | None:
        """Return the explicit or configured overall deadline."""

        if overall_deadline is not None:
            return _normalize_datetime(overall_deadline, field_name="overall_deadline")
        if self.overall_deadline is not None:
            return self.overall_deadline
        if self.overall_timeout is None:
            return None
        if started_at is not None:
            base = _normalize_datetime(started_at, field_name="started_at")
        else:
            base = self._now(now)
        return base + timedelta(seconds=float(self.overall_timeout))

    def remaining_seconds(
        self,
        overall_deadline: datetime | None = None,
        *,
        now: datetime | None = None,
        started_at: datetime | None = None,
    ) -> float | None:
        """Return non-negative seconds until the overall deadline."""

        current = self._now(now)
        overall = self.resolve_overall_deadline(
            overall_deadline,
            now=current,
            started_at=started_at,
        )
        if overall is None:
            return None
        return max(0.0, (overall - current).total_seconds())

    def is_expired(
        self,
        overall_deadline: datetime | None = None,
        *,
        now: datetime | None = None,
        started_at: datetime | None = None,
    ) -> bool:
        """Return whether less than ``min_timeout`` remains overall."""

        remaining = self.remaining_seconds(
            overall_deadline,
            now=now,
            started_at=started_at,
        )
        return remaining is not None and remaining <= self.min_timeout

    def deadline_for_attempt(
        self,
        overall_deadline: datetime | None = None,
        *,
        now: datetime | None = None,
        per_attempt_timeout: Duration | None = None,
        started_at: datetime | None = None,
    ) -> datetime | None:
        """Compute the deadline for one attempt, or ``None`` if no time remains."""

        current = self._now(now)
        overall = self.resolve_overall_deadline(
            overall_deadline,
            now=current,
            started_at=started_at,
        )
        overall_cap: datetime | None = None
        if overall is not None:
            remaining = (overall - current).total_seconds()
            usable_overall = remaining - self.safety_margin
            if usable_overall <= 0.0 or usable_overall <= self.min_timeout:
                return None
            overall_cap = overall - timedelta(seconds=self.safety_margin)

        if per_attempt_timeout is None:
            duration = (
                None
                if self.per_attempt_timeout is None
                else float(self.per_attempt_timeout)
            )
        else:
            duration = _coerce_duration_seconds(
                per_attempt_timeout,
                field_name="per_attempt_timeout",
                minimum=0.0,
            )

        if duration is not None:
            effective_duration = duration - self.safety_margin
            if effective_duration <= 0.0:
                return None
            candidate = current + timedelta(seconds=effective_duration)
        else:
            candidate = overall_cap

        if candidate is None:
            return None
        if overall_cap is not None:
            candidate = min(candidate, overall_cap)
        if candidate <= current:
            return None
        if (candidate - current).total_seconds() < self.min_timeout:
            return None
        return candidate

    def per_attempt_deadline(
        self,
        overall_deadline: datetime | None = None,
        *,
        now: datetime | None = None,
        per_attempt_timeout: Duration | None = None,
        started_at: datetime | None = None,
    ) -> datetime | None:
        """Alias for :meth:`deadline_for_attempt`."""

        return self.deadline_for_attempt(
            overall_deadline,
            now=now,
            per_attempt_timeout=per_attempt_timeout,
            started_at=started_at,
        )

    def attempt_timeout(
        self,
        overall_deadline: datetime | None = None,
        *,
        now: datetime | None = None,
        per_attempt_timeout: Duration | None = None,
        started_at: datetime | None = None,
    ) -> float | None:
        """Return seconds available for the next attempt, or ``None``."""

        current = self._now(now)
        deadline = self.deadline_for_attempt(
            overall_deadline,
            now=current,
            per_attempt_timeout=per_attempt_timeout,
            started_at=started_at,
        )
        if deadline is None:
            return None
        return max(0.0, (deadline - current).total_seconds())

    def timeout_for_attempt(
        self,
        overall_deadline: datetime | None = None,
        *,
        now: datetime | None = None,
        per_attempt_timeout: Duration | None = None,
        started_at: datetime | None = None,
    ) -> float | None:
        """Alias for :meth:`attempt_timeout`."""

        return self.attempt_timeout(
            overall_deadline,
            now=now,
            per_attempt_timeout=per_attempt_timeout,
            started_at=started_at,
        )


__all__ = [
    "BackoffStrategy",
    "Bulkhead",
    "BulkheadRejectedError",
    "BulkheadStateError",
    "BulkheadStats",
    "CircuitBreaker",
    "CircuitBreakerMetrics",
    "CircuitOpenError",
    "CircuitState",
    "CircuitStateChange",
    "DEFAULT_NON_RETRYABLE_EXCEPTION_TYPES",
    "DEFAULT_NON_RETRYABLE_STATUS_CODES",
    "DEFAULT_RETRYABLE_EXCEPTION_TYPES",
    "DEFAULT_RETRYABLE_STATUS_RANGES",
    "DatetimeClock",
    "DatetimeClockLike",
    "Duration",
    "ErrorClassification",
    "MonotonicClock",
    "MonotonicClockLike",
    "RandomSource",
    "ReliabilityError",
    "RetryBudget",
    "RetryBudgetStats",
    "RetryDecision",
    "RetryPolicy",
    "RetryStrategy",
    "StateChangeCallback",
    "TimeoutPolicy",
    "extract_retry_after",
    "parse_retry_after",
]
