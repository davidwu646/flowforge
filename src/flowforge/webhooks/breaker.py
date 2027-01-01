"""Per-endpoint circuit breaker used by webhook delivery."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from .errors import CircuitOpenError, WebhookValidationError
from .models import CircuitState


@dataclass(slots=True)
class _BreakerState:
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: datetime | None = None
    open_until: datetime | None = None
    probe_in_flight: bool = False


class CircuitBreaker:
    """Thread-safe closed/open/half-open breaker keyed by endpoint ID."""

    def __init__(self, *, failure_threshold: int = 5, open_seconds: float = 60.0) -> None:
        if isinstance(failure_threshold, bool) or not isinstance(failure_threshold, int) or failure_threshold < 1:
            raise WebhookValidationError(
                "failure_threshold must be a positive integer",
                field="failure_threshold",
                reason="invalid_circuit_config",
            )
        if (
            isinstance(open_seconds, bool)
            or not isinstance(open_seconds, (int, float))
            or open_seconds <= 0
        ):
            raise WebhookValidationError(
                "circuit_open_seconds must be a positive number",
                field="circuit_open_seconds",
                reason="invalid_circuit_config",
            )
        self.failure_threshold = failure_threshold
        self.open_seconds = float(open_seconds)
        self._lock = threading.RLock()
        self._states: dict[str, _BreakerState] = {}

    def _state_for(self, endpoint_id: str) -> _BreakerState:
        state = self._states.get(endpoint_id)
        if state is None:
            state = _BreakerState()
            self._states[endpoint_id] = state
        return state

    def state(self, endpoint_id: str, *, now: datetime) -> CircuitState:
        with self._lock:
            breaker = self._states.get(endpoint_id)
            if breaker is None:
                return CircuitState.CLOSED
            if (
                breaker.state == CircuitState.OPEN
                and breaker.open_until is not None
                and now >= breaker.open_until
            ):
                return CircuitState.HALF_OPEN
            return breaker.state

    def open_until(self, endpoint_id: str) -> datetime | None:
        with self._lock:
            breaker = self._states.get(endpoint_id)
            if breaker is None or breaker.state != CircuitState.OPEN:
                return None
            return breaker.open_until

    def acquire(self, endpoint_id: str, *, now: datetime) -> None:
        with self._lock:
            breaker = self._state_for(endpoint_id)
            if breaker.state == CircuitState.OPEN:
                if breaker.open_until is None or now >= breaker.open_until:
                    breaker.state = CircuitState.HALF_OPEN
                    breaker.probe_in_flight = True
                    return
                retry_after = max(0.0, (breaker.open_until - now).total_seconds())
                raise CircuitOpenError(
                    endpoint_id,
                    retry_after_seconds=retry_after,
                    open_until=breaker.open_until,
                )
            if breaker.state == CircuitState.HALF_OPEN:
                if breaker.probe_in_flight:
                    raise CircuitOpenError(
                        endpoint_id,
                        retry_after_seconds=0.0,
                        open_until=breaker.open_until,
                        reason="half_open_probe_in_flight",
                    )
                breaker.probe_in_flight = True

    def record_success(self, endpoint_id: str) -> None:
        with self._lock:
            breaker = self._state_for(endpoint_id)
            breaker.state = CircuitState.CLOSED
            breaker.consecutive_failures = 0
            breaker.opened_at = None
            breaker.open_until = None
            breaker.probe_in_flight = False

    def record_failure(self, endpoint_id: str, *, now: datetime) -> None:
        with self._lock:
            breaker = self._state_for(endpoint_id)
            breaker.probe_in_flight = False
            breaker.consecutive_failures += 1
            if (
                breaker.state == CircuitState.HALF_OPEN
                or breaker.consecutive_failures >= self.failure_threshold
            ):
                breaker.state = CircuitState.OPEN
                breaker.opened_at = now
                breaker.open_until = now + timedelta(seconds=self.open_seconds)

    def release_probe(self, endpoint_id: str) -> None:
        with self._lock:
            breaker = self._states.get(endpoint_id)
            if breaker is not None:
                breaker.probe_in_flight = False

    def reset(self, endpoint_id: str | None = None) -> None:
        with self._lock:
            if endpoint_id is None:
                self._states.clear()
            else:
                self._states.pop(endpoint_id, None)


__all__ = ["CircuitBreaker"]
