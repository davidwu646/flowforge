"""Thread-safe per-key token-bucket rate limiting."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import RLock

from ._validation import (
    validate_finite_number,
    validate_positive_number,
    validate_text,
)
from .errors import RateLimitValidationError
from .models import DEFAULT_IDLE_TIMEOUT_SECONDS, MAX_KEY_LENGTH, RateLimitResult


@dataclass(slots=True)
class _Bucket:
    tokens: float
    last_refill_at: float
    last_accessed_at: float


class TokenBucketRateLimiter:
    """In-memory token-bucket limiter with independent buckets per key.

    Each key starts with a full bucket of ``capacity`` tokens and refills at
    ``refill_rate`` tokens per second up to ``capacity``. Costs greater than
    ``capacity`` are rejected because no amount of refill can ever satisfy
    them. Denied acquisitions do not consume tokens.

    ``peek`` is a read-only view: it neither consumes tokens nor creates or
    refreshes bucket state. Call ``prune`` periodically to evict buckets that
    have been idle for at least ``idle_timeout_seconds``.
    """

    def __init__(
        self,
        capacity: float,
        refill_rate: float,
        *,
        idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._capacity = validate_positive_number(
            capacity,
            field_name="capacity",
            error_cls=RateLimitValidationError,
        )
        self._refill_rate = validate_positive_number(
            refill_rate,
            field_name="refill_rate",
            error_cls=RateLimitValidationError,
        )
        self._idle_timeout_seconds = validate_positive_number(
            idle_timeout_seconds,
            field_name="idle_timeout_seconds",
            error_cls=RateLimitValidationError,
        )
        if clock is not None and not callable(clock):
            raise RateLimitValidationError(
                "clock must be callable or None",
                details={
                    "field": "clock",
                    "value_type": type(clock).__name__,
                },
            )
        self._clock: Callable[[], float] = time.monotonic if clock is None else clock
        self._lock = RLock()
        self._buckets: dict[str, _Bucket] = {}

    @property
    def capacity(self) -> float:
        """Maximum number of tokens held by each bucket."""

        return self._capacity

    @property
    def refill_rate(self) -> float:
        """Tokens replenished per second for each bucket."""

        return self._refill_rate

    @property
    def idle_timeout_seconds(self) -> float:
        """Age after which an idle bucket may be pruned."""

        return self._idle_timeout_seconds

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)

    def _now(self) -> float:
        return validate_finite_number(
            self._clock(),
            field_name="clock()",
            error_cls=RateLimitValidationError,
        )

    def _validate_key(self, key: object) -> str:
        return validate_text(
            key,
            field_name="key",
            max_length=MAX_KEY_LENGTH,
            error_cls=RateLimitValidationError,
        )

    def _validate_cost(self, cost: object) -> float:
        normalized_cost = validate_positive_number(
            cost,
            field_name="cost",
            error_cls=RateLimitValidationError,
        )
        if normalized_cost > self._capacity:
            raise RateLimitValidationError(
                "cost must not exceed capacity",
                details={
                    "field": "cost",
                    "cost": normalized_cost,
                    "capacity": self._capacity,
                },
            )
        return normalized_cost

    def _refilled_tokens(self, bucket: _Bucket, now: float) -> float:
        elapsed = now - bucket.last_refill_at
        if elapsed <= 0.0:
            return bucket.tokens
        return min(self._capacity, bucket.tokens + elapsed * self._refill_rate)

    def try_acquire(self, key: str, cost: float = 1.0) -> RateLimitResult:
        """Attempt to consume *cost* tokens from *key*'s bucket."""

        normalized_key = self._validate_key(key)
        normalized_cost = self._validate_cost(cost)
        now = self._now()

        with self._lock:
            bucket = self._buckets.get(normalized_key)
            if bucket is None:
                bucket = _Bucket(
                    tokens=self._capacity,
                    last_refill_at=now,
                    last_accessed_at=now,
                )
                self._buckets[normalized_key] = bucket
            else:
                bucket.tokens = self._refilled_tokens(bucket, now)
                bucket.last_refill_at = now
                bucket.last_accessed_at = now

            tokens = bucket.tokens
            if tokens >= normalized_cost:
                tokens -= normalized_cost
                if tokens < 0.0:
                    tokens = 0.0
                allowed = True
                retry_after_seconds = 0.0
            else:
                allowed = False
                retry_after_seconds = (
                    normalized_cost - tokens
                ) / self._refill_rate

            bucket.tokens = tokens
            reset_at = now + max(0.0, self._capacity - tokens) / self._refill_rate
            return RateLimitResult(
                allowed=allowed,
                remaining=tokens,
                retry_after_seconds=retry_after_seconds,
                reset_at=reset_at,
            )

    def peek(self, key: str, cost: float = 1.0) -> RateLimitResult:
        """Inspect available capacity for *key* without consuming tokens."""

        normalized_key = self._validate_key(key)
        normalized_cost = self._validate_cost(cost)
        now = self._now()

        with self._lock:
            bucket = self._buckets.get(normalized_key)
            if bucket is None:
                tokens = self._capacity
                reset_at = now
            else:
                tokens = self._refilled_tokens(bucket, now)
                reset_at = now + max(0.0, self._capacity - tokens) / self._refill_rate

            allowed = tokens >= normalized_cost
            retry_after_seconds = 0.0
            if not allowed:
                retry_after_seconds = (
                    normalized_cost - tokens
                ) / self._refill_rate
            return RateLimitResult(
                allowed=allowed,
                remaining=tokens,
                retry_after_seconds=retry_after_seconds,
                reset_at=reset_at,
            )

    def prune(
        self,
        now: float | None = None,
        *,
        idle_timeout_seconds: float | None = None,
    ) -> int:
        """Remove idle buckets and return the number of evicted keys."""

        effective_now = self._now() if now is None else validate_finite_number(
            now,
            field_name="now",
            error_cls=RateLimitValidationError,
        )
        timeout = (
            self._idle_timeout_seconds
            if idle_timeout_seconds is None
            else validate_positive_number(
                idle_timeout_seconds,
                field_name="idle_timeout_seconds",
                error_cls=RateLimitValidationError,
            )
        )

        with self._lock:
            stale_keys = [
                key
                for key, bucket in self._buckets.items()
                if effective_now - bucket.last_accessed_at >= timeout
            ]
            for key in stale_keys:
                del self._buckets[key]
            return len(stale_keys)
