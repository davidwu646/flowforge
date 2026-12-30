"""Outbox publishing, retries, full-jitter backoff, and consumer deduplication."""

from __future__ import annotations

import math
import random
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol, runtime_checkable

from .errors import (
    OutboxValidationError,
    PublisherError,
)
from .models import (
    DEFAULT_MAX_ATTEMPTS,
    MAX_ERROR_LENGTH,
    MAX_IDENTIFIER_LENGTH,
    ClockLike,
    OutboxMessage,
    OutboxState,
    duration_delta,
    normalize_utc,
    resolve_clock,
)
from .store import OutboxStore

EventCallback = Callable[[str, dict[str, Any]], None]
RandomLike = Any


@runtime_checkable
class Publisher(Protocol):
    """Destination contract for outbox message publication."""

    def publish(self, message: OutboxMessage) -> None:
        """Publish one message or raise an exception to signal failure."""


class InMemoryPublisher:
    """Thread-safe recording publisher with deterministic failure injection."""

    def __init__(
        self,
        *,
        fail_next: int = 0,
        fail_event_types: Iterable[str] | None = None,
        error_factory: Callable[[OutboxMessage], BaseException] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._remaining_failures = self._validate_count(fail_next, field_name="fail_next")
        self.fail_event_types: set[str] = set()
        if fail_event_types is not None:
            for event_type in fail_event_types:
                self._validate_event_type(event_type)
                self.fail_event_types.add(event_type)
        if error_factory is not None and not callable(error_factory):
            raise OutboxValidationError("error_factory must be callable")
        self._error_factory = error_factory
        self._published: list[OutboxMessage] = []
        self._attempts = 0
        self._failures = 0

    @staticmethod
    def _validate_count(value: object, *, field_name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise OutboxValidationError(
                f"{field_name} must be a non-negative integer",
                details={"field": field_name, "value": repr(value)},
            )
        return value

    @staticmethod
    def _validate_event_type(value: object) -> str:
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > MAX_IDENTIFIER_LENGTH
        ):
            raise OutboxValidationError("event_type must be a non-empty string")
        return value

    def fail_next(self, count: int = 1) -> None:
        """Fail the next *count* publish attempts with an injected error."""

        validated = self._validate_count(count, field_name="count")
        with self._lock:
            self._remaining_failures = validated

    def fail_event_type(self, *event_types: str) -> None:
        """Add event types that should fail until cleared."""

        if not event_types:
            raise OutboxValidationError("at least one event_type is required")
        validated = [self._validate_event_type(event_type) for event_type in event_types]
        with self._lock:
            self.fail_event_types.update(validated)

    def clear_fail_event_types(self) -> None:
        """Stop injecting failures for event types."""

        with self._lock:
            self.fail_event_types.clear()

    def clear_failures(self) -> None:
        """Reset one-shot and event-type failure injection."""

        with self._lock:
            self._remaining_failures = 0
            self.fail_event_types.clear()

    def publish(self, message: OutboxMessage) -> None:
        """Record *message* or raise an injected failure."""

        if not isinstance(message, OutboxMessage):
            raise OutboxValidationError("message must be an OutboxMessage")
        with self._lock:
            self._attempts += 1
            event_failure = message.event_type in self.fail_event_types
            one_shot_failure = self._remaining_failures > 0
            should_fail = event_failure or one_shot_failure
            if one_shot_failure:
                self._remaining_failures -= 1
            if should_fail:
                self._failures += 1
        if should_fail:
            if self._error_factory is not None:
                error = self._error_factory(message)
                if not isinstance(error, BaseException):
                    raise TypeError("error_factory must return an exception")
                raise error
            raise PublisherError(
                f"Injected publish failure for event type {message.event_type!r}",
                details={"message_id": message.message_id, "event_type": message.event_type},
            )
        with self._lock:
            self._published.append(message.clone())

    @property
    def published(self) -> list[OutboxMessage]:
        """Return safe clones of successfully published messages."""

        with self._lock:
            return [message.clone() for message in self._published]

    published_messages = published

    @property
    def attempts(self) -> int:
        """Return the number of publish calls, successful or failed."""

        with self._lock:
            return self._attempts

    @property
    def failures(self) -> int:
        """Return the number of injected failures."""

        with self._lock:
            return self._failures

    @property
    def remaining_failures(self) -> int:
        """Return the number of one-shot failures still pending."""

        with self._lock:
            return self._remaining_failures


@dataclass(frozen=True, slots=True)
class OutboxDispatcherConfig:
    """Dispatcher batch, lease, retry, backoff, and ordering configuration."""

    batch_size: int = 100
    lease_seconds: float = 30.0
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 300.0
    ordered_partitions: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.batch_size, bool) or not isinstance(self.batch_size, int) or self.batch_size < 1:
            raise OutboxValidationError("batch_size must be a positive integer")
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int) or self.max_attempts < 1:
            raise OutboxValidationError("max_attempts must be a positive integer")
        for name, value in (("lease_seconds", self.lease_seconds),
                            ("backoff_base_seconds", self.backoff_base_seconds),
                            ("backoff_max_seconds", self.backoff_max_seconds)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise OutboxValidationError(f"{name} must be a finite number")
            number = float(value)
            if not math.isfinite(number) or (number <= 0 if name == "lease_seconds" else number < 0):
                raise OutboxValidationError(f"{name} is outside its allowed range")
            object.__setattr__(self, name, number)
        if self.backoff_max_seconds < self.backoff_base_seconds:
            raise OutboxValidationError("backoff_max_seconds must be >= backoff_base_seconds")
        if not isinstance(self.ordered_partitions, bool):
            raise OutboxValidationError("ordered_partitions must be a boolean")

    @property
    def lease(self) -> float:
        """Short alias for :attr:`lease_seconds`."""
        return self.lease_seconds

    @property
    def backoff_base(self) -> float:
        """Short alias for :attr:`backoff_base_seconds`."""
        return self.backoff_base_seconds

    @property
    def backoff_max(self) -> float:
        """Short alias for :attr:`backoff_max_seconds`."""
        return self.backoff_max_seconds


OutboxConfig = OutboxDispatcherConfig


@dataclass(frozen=True, slots=True)
class DispatchResult:
    """Counters produced by one :meth:`OutboxDispatcher.run_once` call."""

    claimed: int = 0
    published: int = 0
    delivered: int = 0
    publish_failures: int = 0
    retried: int = 0
    dead_lettered: int = 0
    ack_failures: int = 0

    @property
    def failed(self) -> int:
        """Alias for :attr:`publish_failures`."""

        return self.publish_failures

    def to_dict(self) -> dict[str, int]:
        """Return a JSON-compatible result dictionary."""
        return {field: getattr(self, field) for field in (
            "claimed", "published", "delivered", "publish_failures",
            "retried", "dead_lettered", "ack_failures",
        )}


@dataclass(frozen=True, slots=True)
class OutboxMetrics:
    """Immutable snapshot of cumulative dispatcher metrics."""

    runs: int = 0
    claimed: int = 0
    published: int = 0
    publish_failures: int = 0
    delivered: int = 0
    retried: int = 0
    dead_lettered: int = 0
    ack_failures: int = 0
    callback_errors: int = 0

    @property
    def failed(self) -> int:
        """Alias for :attr:`publish_failures`."""

        return self.publish_failures

    def to_dict(self) -> dict[str, int]:
        """Return a JSON-compatible metrics dictionary."""
        return {field: getattr(self, field) for field in (
            "runs", "claimed", "published", "publish_failures", "delivered",
            "retried", "dead_lettered", "ack_failures", "callback_errors",
        )}


class OutboxDispatcher:
    """Claim, publish, acknowledge, and retry outbox messages.

    Publishing is at-least-once: a crash after publish but before acknowledgement
    results in redelivery. Consumers should use :class:`ConsumerDedupe` for
    idempotent processing.
    """

    def __init__(
        self,
        store: OutboxStore,
        publisher: Publisher,
        *,
        config: OutboxDispatcherConfig | None = None,
        worker_id: str | None = None,
        clock: ClockLike | None = None,
        rng: RandomLike | None = None,
        on_event: EventCallback | None = None,
        event_callback: EventCallback | None = None,
        batch_size: int | None = None,
        lease_seconds: float | None = None,
        lease: float | None = None,
        max_attempts: int | None = None,
        backoff_base_seconds: float | None = None,
        backoff_max_seconds: float | None = None,
        backoff_base: float | None = None,
        backoff_max: float | None = None,
        ordered_partitions: bool | None = None,
    ) -> None:
        if not isinstance(store, OutboxStore):
            raise OutboxValidationError("store must implement OutboxStore")
        if not isinstance(publisher, Publisher):
            raise OutboxValidationError("publisher must implement Publisher")
        if lease_seconds is not None and lease is not None:
            raise OutboxValidationError("Specify lease_seconds or lease, not both")
        if backoff_base_seconds is not None and backoff_base is not None:
            raise OutboxValidationError("Specify backoff_base_seconds or backoff_base, not both")
        if backoff_max_seconds is not None and backoff_max is not None:
            raise OutboxValidationError("Specify backoff_max_seconds or backoff_max, not both")
        base = OutboxDispatcherConfig() if config is None else config
        if not isinstance(base, OutboxDispatcherConfig):
            raise OutboxValidationError("config must be an OutboxDispatcherConfig")
        updates: dict[str, Any] = {}
        for field_name, value in (
            ("batch_size", batch_size),
            ("lease_seconds", lease_seconds if lease_seconds is not None else lease),
            ("max_attempts", max_attempts),
            ("backoff_base_seconds", backoff_base_seconds if backoff_base_seconds is not None else backoff_base),
            ("backoff_max_seconds", backoff_max_seconds if backoff_max_seconds is not None else backoff_max),
            ("ordered_partitions", ordered_partitions),
        ):
            if value is not None:
                updates[field_name] = value
        self._config = OutboxDispatcherConfig(**{**asdict(base), **updates}) if updates else base
        if worker_id is None:
            worker_id = f"outbox-{uuid.uuid4().hex[:12]}"
        self._worker_id = self._validate_worker(worker_id)
        self._now = resolve_clock(clock)
        self._rng_uniform, self._rng_random = self._resolve_rng(rng)
        for name, callback in (("on_event", on_event), ("event_callback", event_callback)):
            if callback is not None and not callable(callback):
                raise OutboxValidationError(f"{name} must be callable")
        if on_event is not None and event_callback is not None and on_event is not event_callback:
            raise OutboxValidationError("Specify on_event or event_callback, not both")
        callback = on_event if on_event is not None else event_callback
        self._callbacks: list[EventCallback] = [] if callback is None else [callback]
        self._callbacks_lock = threading.RLock()
        self._metrics_lock = threading.RLock()
        self._metric_values = dict.fromkeys(
            ("runs", "claimed", "published", "publish_failures", "delivered",
             "retried", "dead_lettered", "ack_failures", "callback_errors"), 0,
        )
        self._store = store
        self._publisher = publisher

    @staticmethod
    def _validate_worker(worker_id: object) -> str:
        if (not isinstance(worker_id, str) or not worker_id.strip()
                or len(worker_id) > MAX_IDENTIFIER_LENGTH
                or any(ord(char) < 32 or ord(char) == 127 for char in worker_id)):
            raise OutboxValidationError("worker_id must be a non-empty printable string")
        return worker_id

    @staticmethod
    def _resolve_rng(rng: RandomLike | None) -> tuple[Callable[[float, float], float] | None, Callable[[], float]]:
        if rng is None:
            return None, random.random
        uniform = getattr(rng, "uniform", None)
        if callable(uniform):
            return uniform, random.random
        random_fn = getattr(rng, "random", None)
        if callable(random_fn):
            return None, random_fn
        if callable(rng):
            return None, rng
        raise OutboxValidationError("rng must provide uniform(), random(), or be callable",
                                    details={"value_type": type(rng).__name__})

    @property
    def config(self) -> OutboxDispatcherConfig:
        """Return the immutable dispatcher configuration."""

        return self._config

    @property
    def worker_id(self) -> str:
        """Return the default worker identifier used for claims."""

        return self._worker_id

    def add_event_callback(self, callback: EventCallback) -> None:
        """Register an isolated event callback."""

        if not callable(callback):
            raise OutboxValidationError("callback must be callable")
        with self._callbacks_lock:
            if callback not in self._callbacks:
                self._callbacks.append(callback)

    def clear_event_callbacks(self) -> None:
        """Remove all registered event callbacks."""

        with self._callbacks_lock:
            self._callbacks.clear()

    def backoff_delay(self, failed_attempt: int) -> float:
        """Return a full-jitter exponential delay in ``[0, capped_backoff]``."""

        if isinstance(failed_attempt, bool) or not isinstance(failed_attempt, int) or failed_attempt < 1:
            raise OutboxValidationError("failed_attempt must be a positive integer")
        base = self._config.backoff_base_seconds
        maximum = self._config.backoff_max_seconds
        if base == 0.0 or maximum == 0.0:
            return 0.0
        try:
            cap = min(maximum, math.ldexp(base, min(failed_attempt - 1, 1023)))
        except OverflowError:
            cap = maximum
        if self._rng_uniform is not None:
            delay = float(self._rng_uniform(0.0, cap))
            if not math.isfinite(delay):
                return 0.0
            return max(0.0, min(cap, delay))
        sample = float(self._rng_random())
        if not math.isfinite(sample):
            sample = 0.0
        return cap * max(0.0, min(1.0, sample))

    def _add_metrics(self, **increments: int) -> None:
        with self._metrics_lock:
            for name, increment in increments.items():
                self._metric_values[name] += increment

    def metrics(self) -> OutboxMetrics:
        """Return a consistent cumulative metrics snapshot."""

        with self._metrics_lock:
            return OutboxMetrics(**self._metric_values)

    def reset_metrics(self) -> None:
        """Reset all cumulative metrics to zero."""

        with self._metrics_lock:
            for name in self._metric_values:
                self._metric_values[name] = 0

    def _emit(self, name: str, details: Mapping[str, Any]) -> None:
        with self._callbacks_lock:
            callbacks = tuple(self._callbacks)
        if not callbacks:
            return
        try:
            occurred_at = self._now().isoformat()
        except Exception:
            occurred_at = None
        base = {"occurred_at": occurred_at, "worker_id": self._worker_id}
        base.update(details)
        for callback in callbacks:
            try:
                callback(name, dict(base))
            except Exception:
                self._add_metrics(callback_errors=1)

    @staticmethod
    def _error_text(error: BaseException) -> str:
        detail = str(error)
        text = f"{type(error).__name__}: {detail}" if detail else type(error).__name__
        return text[:MAX_ERROR_LENGTH]

    def run_once(self, worker_id: str | None = None) -> DispatchResult:
        """Claim one batch, publish each message, and record its outcome."""

        worker = self._worker_id if worker_id is None else self._validate_worker(worker_id)
        self._add_metrics(runs=1)
        claimed = self._store.claim_batch(
            worker,
            self._config.batch_size,
            self._config.lease_seconds,
            ordered_partitions=self._config.ordered_partitions,
            max_attempts=self._config.max_attempts,
        )
        self._add_metrics(claimed=len(claimed))
        self._emit("batch_claimed", {"count": len(claimed)})

        published = delivered = publish_failures = retried = dead_lettered = ack_failures = 0
        for message in claimed:
            common = {
                "message_id": message.message_id,
                "event_type": message.event_type,
                "aggregate_type": message.aggregate_type,
                "aggregate_id": message.aggregate_id,
                "attempt": message.attempts,
                "fencing_token": message.fencing_token,
            }
            try:
                self._publisher.publish(message)
            except Exception as exc:
                publish_failures += 1
                self._add_metrics(publish_failures=1)
                delay = self.backoff_delay(message.attempts)
                error_text = self._error_text(exc)
                try:
                    updated = self._store.mark_failed(
                        message.message_id,
                        exc,
                        message.fencing_token,
                        worker_id=worker,
                        delay_seconds=delay,
                        max_attempts=self._config.max_attempts,
                    )
                except Exception as ack_error:
                    ack_failures += 1
                    self._add_metrics(ack_failures=1)
                    self._emit(
                        "ack_failed",
                        {**common, "error": error_text, "ack_error": self._error_text(ack_error)},
                    )
                    continue
                if updated.state is OutboxState.DEAD:
                    dead_lettered += 1
                    self._add_metrics(dead_lettered=1)
                    self._emit("dead_lettered", {**common, "error": error_text})
                else:
                    retried += 1
                    self._add_metrics(retried=1)
                    self._emit(
                        "failed",
                        {
                            **common,
                            "error": error_text,
                            "delay_seconds": delay,
                            "next_available_at": updated.available_at.isoformat(),
                        },
                    )
                continue

            published += 1
            self._add_metrics(published=1)
            try:
                self._store.mark_delivered(
                    message.message_id,
                    message.fencing_token,
                    worker_id=worker,
                )
            except Exception as ack_error:
                ack_failures += 1
                self._add_metrics(ack_failures=1)
                self._emit("ack_failed", {**common, "ack_error": self._error_text(ack_error)})
                continue
            delivered += 1
            self._add_metrics(delivered=1)
            self._emit("delivered", common)

        return DispatchResult(len(claimed), published, delivered, publish_failures,
                              retried, dead_lettered, ack_failures)


class ConsumerDedupe:
    """Thread-safe TTL deduplication cache for at-least-once consumers."""

    def __init__(self, ttl_seconds: float = 300.0, *, clock: ClockLike | None = None) -> None:
        self._ttl = self._validate_ttl(ttl_seconds)
        self._now = resolve_clock(clock)
        self._lock = threading.RLock()
        self._seen: dict[str, datetime] = {}

    @staticmethod
    def _validate_ttl(value: object) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise OutboxValidationError("ttl_seconds must be a positive finite number")
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            raise OutboxValidationError("ttl_seconds must be a positive finite number")
        return number

    @staticmethod
    def _validate_key(value: object) -> str:
        if (not isinstance(value, str) or not value.strip()
                or len(value) > MAX_IDENTIFIER_LENGTH
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise OutboxValidationError("dedupe key must be a non-empty printable string")
        return value

    @staticmethod
    def key_for(message: OutboxMessage) -> str:
        """Return the consumer key, preferring ``idempotency_key``."""

        if not isinstance(message, OutboxMessage):
            raise OutboxValidationError("message must be an OutboxMessage")
        return message.idempotency_key or message.message_id

    def check_and_mark(self, key: str, *, ttl_seconds: float | None = None) -> bool:
        """Return ``True`` and record *key* on first use, ``False`` if still live."""

        validated_key = self._validate_key(key)
        ttl = self._ttl if ttl_seconds is None else self._validate_ttl(ttl_seconds)
        now = self._now()
        expires_at = now + timedelta(seconds=ttl)
        with self._lock:
            existing = self._seen.get(validated_key)
            if existing is not None and existing > now:
                return False
            self._seen[validated_key] = expires_at
            return True

    def contains(self, key: str) -> bool:
        """Return whether *key* has an unexpired mark, without recording it."""

        validated_key = self._validate_key(key)
        now = self._now()
        with self._lock:
            existing = self._seen.get(validated_key)
            if existing is None:
                return False
            if existing <= now:
                del self._seen[validated_key]
                return False
            return True

    def forget(self, key: str) -> bool:
        """Remove one dedupe key and return whether it was present."""

        validated_key = self._validate_key(key)
        with self._lock:
            return self._seen.pop(validated_key, None) is not None

    def prune(self) -> int:
        """Remove all expired keys and return the number removed."""

        now = self._now()
        with self._lock:
            expired = [key for key, expires_at in self._seen.items() if expires_at <= now]
            for key in expired:
                del self._seen[key]
            return len(expired)

    def clear(self) -> None:
        """Remove all recorded keys."""

        with self._lock:
            self._seen.clear()

    def __len__(self) -> int:
        self.prune()
        with self._lock:
            return len(self._seen)


__all__ = [
    "ConsumerDedupe", "DispatchResult", "EventCallback", "InMemoryPublisher",
    "OutboxConfig", "OutboxDispatcher", "OutboxDispatcherConfig", "OutboxMetrics", "Publisher",
]
