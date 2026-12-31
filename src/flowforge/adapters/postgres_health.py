"""Health checks, slow-query fingerprints, and read/write routing."""

from __future__ import annotations

import math
import re
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from threading import Lock
from typing import Any

from .errors import AdapterConnectionError
from .postgres_pool import PostgresConnectionPool

_STRING_LITERAL = re.compile(r"'(?:''|\\.|[^'])*'")
_DOLLAR_LITERAL = re.compile(
    r"(?P<tag>\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$).*?(?P=tag)",
    re.DOTALL,
)
_NUMBER_LITERAL = re.compile(r"(?<![A-Za-z_$])(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?")
_WHITESPACE = re.compile(r"\s+")
_LINE_COMMENT = re.compile(r"--[^\n]*")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)


def fingerprint_sql(sql: str) -> str:
    """Normalize a SQL statement for stable slow-query aggregation."""

    if not isinstance(sql, str):
        raise TypeError("sql must be a string")
    normalized = _BLOCK_COMMENT.sub(" ", sql)
    normalized = _LINE_COMMENT.sub(" ", normalized)
    normalized = _DOLLAR_LITERAL.sub("?", normalized)
    normalized = _STRING_LITERAL.sub("?", normalized)
    normalized = _NUMBER_LITERAL.sub("?", normalized)
    normalized = _WHITESPACE.sub(" ", normalized).strip()
    if normalized.endswith(";"):
        normalized = normalized[:-1].rstrip()
    return normalized


@dataclass(frozen=True, slots=True)
class SlowQuery:
    """One query observed above the configured slow-query threshold."""

    fingerprint: str
    sql: str
    duration_ms: float


class QueryTimer:
    """Record SQL statements whose latency exceeds a threshold."""

    def __init__(
        self,
        threshold_ms: float = 100.0,
        *,
        max_records: int = 1000,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if isinstance(threshold_ms, bool) or not isinstance(threshold_ms, (int, float)):
            raise ValueError("threshold_ms must be a non-negative finite number")
        if not math.isfinite(float(threshold_ms)) or float(threshold_ms) < 0:
            raise ValueError("threshold_ms must be a non-negative finite number")
        if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records <= 0:
            raise ValueError("max_records must be a positive integer")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.threshold_ms = float(threshold_ms)
        self.max_records = max_records
        self._clock = clock
        self._records: deque[SlowQuery] = deque(maxlen=max_records)
        self._lock = Lock()
        self.total_queries = 0
        self.slow_queries = 0

    @property
    def records(self) -> tuple[SlowQuery, ...]:
        with self._lock:
            return tuple(self._records)

    def record(self, sql: str, duration_ms: float) -> SlowQuery | None:
        """Record a completed query and return a slow-query entry when over threshold."""

        if isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)):
            raise ValueError("duration_ms must be a non-negative finite number")
        duration = float(duration_ms)
        if not math.isfinite(duration) or duration < 0:
            raise ValueError("duration_ms must be a non-negative finite number")
        with self._lock:
            self.total_queries += 1
            if duration <= self.threshold_ms:
                return None
            entry = SlowQuery(
                fingerprint=fingerprint_sql(sql),
                sql=sql.strip(),
                duration_ms=duration,
            )
            self._records.append(entry)
            self.slow_queries += 1
            return entry

    def timed(self, sql: str):
        """Return a context manager that times one SQL execution."""

        timer = self

        class _TimedQuery:
            def __enter__(self) -> _TimedQuery:
                self.start = timer._clock()
                return self

            def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
                elapsed_ms = (timer._clock() - self.start) * 1000.0
                timer.record(sql, elapsed_ms)

        return _TimedQuery()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counts: dict[str, int] = {}
            for entry in self._records:
                counts[entry.fingerprint] = counts.get(entry.fingerprint, 0) + 1
            return {
                "threshold_ms": self.threshold_ms,
                "total_queries": self.total_queries,
                "slow_queries": self.slow_queries,
                "records": len(self._records),
                "fingerprints": dict(sorted(counts.items())),
            }

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


@dataclass(frozen=True, slots=True)
class LatencyStats:
    """Aggregate ``SELECT 1`` health-check latency statistics."""

    samples: int
    successes: int
    failures: int
    last_ms: float | None
    min_ms: float | None
    max_ms: float | None
    avg_ms: float | None


class PostgresHealthChecker:
    """Run ``SELECT 1`` probes and maintain rolling latency statistics."""

    def __init__(
        self,
        pool: PostgresConnectionPool,
        *,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._pool = pool
        self._clock = clock
        self._lock = Lock()
        self._samples = 0
        self._successes = 0
        self._failures = 0
        self._last_ms: float | None = None
        self._min_ms: float | None = None
        self._max_ms: float | None = None
        self._total_ms = 0.0

    def latency_stats(self) -> LatencyStats:
        with self._lock:
            avg = self._total_ms / self._successes if self._successes else None
            return LatencyStats(
                samples=self._samples,
                successes=self._successes,
                failures=self._failures,
                last_ms=self._last_ms,
                min_ms=self._min_ms,
                max_ms=self._max_ms,
                avg_ms=avg,
            )

    def check(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Probe the pool using ``SELECT 1`` and return a health snapshot."""

        started = self._clock()
        success = False
        error_type: str | None = None
        try:
            with self._pool.acquire(timeout=timeout) as connection:
                cursor: Any = None
                try:
                    cursor = connection.cursor()
                    cursor.execute("SELECT 1")
                    cursor.fetchone()
                except Exception as exc:
                    error_type = type(exc).__name__
                finally:
                    if cursor is not None:
                        close = getattr(cursor, "close", None)
                        if callable(close):
                            try:
                                close()
                            except Exception:
                                pass
                if error_type is None:
                    success = True
                else:
                    self._pool.discard(connection)
        except AdapterConnectionError as exc:
            error_type = exc.code
        latency_ms = max(0.0, (self._clock() - started) * 1000.0)
        with self._lock:
            self._samples += 1
            self._last_ms = latency_ms
            if success:
                self._successes += 1
                self._total_ms += latency_ms
                self._min_ms = (
                    latency_ms if self._min_ms is None else min(self._min_ms, latency_ms)
                )
                self._max_ms = (
                    latency_ms if self._max_ms is None else max(self._max_ms, latency_ms)
                )
            else:
                self._failures += 1
        stats = self._pool.stats()
        return {
            "healthy": success,
            "latency_ms": latency_ms,
            "error_type": error_type,
            "latency": self.latency_stats(),
            "pool": {
                "checked_out": stats.checked_out,
                "created": stats.created,
                "discarded": stats.discarded,
                "idle": stats.idle,
                "max_size": stats.max_size,
                "waiting": stats.waiting,
                "closed": stats.closed,
            },
        }


@dataclass(slots=True)
class _ReplicaState:
    target: Any
    healthy: bool = True
    failed_at: float | None = None
    failures: int = 0
    successes: int = 0


class ReadWriteRouter:
    """Route writes to primary and reads round-robin across replicas.

    Failed replicas are ejected immediately and become probe candidates after
    ``replica_cooldown_s``. A successful probe (or explicit ``report_success``)
    restores the replica. With no available replica, reads fall back to primary.
    """

    def __init__(
        self,
        primary: Any,
        replicas: Iterable[Any] = (),
        *,
        clock: Callable[[], float] = time.monotonic,
        replica_cooldown_s: float = 30.0,
        health_check: Callable[[Any], bool] | None = None,
    ) -> None:
        if not callable(clock):
            raise TypeError("clock must be callable")
        if replica_cooldown_s < 0 or not math.isfinite(replica_cooldown_s):
            raise ValueError("replica_cooldown_s must be non-negative and finite")
        replica_list = list(replicas)
        if any(replica is primary for replica in replica_list):
            raise ValueError("primary must not also be configured as a replica")
        if health_check is not None and not callable(health_check):
            raise TypeError("health_check must be callable or None")
        self._primary = primary
        self._replicas = [_ReplicaState(target=replica) for replica in replica_list]
        self._clock = clock
        self._cooldown = float(replica_cooldown_s)
        self._health_check = health_check
        self._next_index = 0
        self._lock = Lock()

    @property
    def primary(self) -> Any:
        return self._primary

    @property
    def replicas(self) -> tuple[Any, ...]:
        return tuple(state.target for state in self._replicas)

    def writer(self) -> Any:
        """Return the primary target for write operations."""

        return self._primary

    def _eligible(self, state: _ReplicaState, now: float) -> bool:
        if state.healthy:
            return True
        if state.failed_at is None or now - state.failed_at < self._cooldown:
            return False
        if self._health_check is None:
            state.healthy = True
            state.failed_at = None
            return True
        try:
            recovered = bool(self._health_check(state.target))
        except Exception:
            recovered = False
        if recovered:
            state.healthy = True
            state.failed_at = None
        else:
            state.failed_at = now
        return recovered

    def reader(self) -> Any:
        """Return the next available replica, or primary as fallback."""

        with self._lock:
            if not self._replicas:
                return self._primary
            now = self._clock()
            count = len(self._replicas)
            for offset in range(count):
                index = (self._next_index + offset) % count
                state = self._replicas[index]
                if self._eligible(state, now):
                    self._next_index = (index + 1) % count
                    return state.target
            return self._primary

    def report_failure(self, target: Any, error: BaseException | None = None) -> bool:
        """Eject *target* from read rotation; returns whether it was a replica."""

        with self._lock:
            for state in self._replicas:
                if state.target is target:
                    state.healthy = False
                    state.failed_at = self._clock()
                    state.failures += 1
                    return True
            return False

    def report_success(self, target: Any) -> bool:
        """Restore *target* to read rotation; returns whether it was a replica."""

        with self._lock:
            for state in self._replicas:
                if state.target is target:
                    state.healthy = True
                    state.failed_at = None
                    state.successes += 1
                    return True
            return False

    def execute_write(self, operation: Callable[[Any], Any]) -> Any:
        """Execute a write callable against primary."""

        return operation(self.writer())

    def execute_read(self, operation: Callable[[Any], Any]) -> Any:
        """Try available replicas in round-robin order, then primary."""

        tried: set[int] = set()
        for _ in range(len(self._replicas)):
            with self._lock:
                now = self._clock()
                selected: _ReplicaState | None = None
                count = len(self._replicas)
                for offset in range(count):
                    index = (self._next_index + offset) % count
                    state = self._replicas[index]
                    if id(state.target) in tried:
                        continue
                    if self._eligible(state, now):
                        selected = state
                        self._next_index = (index + 1) % count
                        break
            if selected is None:
                break
            tried.add(id(selected.target))
            try:
                result = operation(selected.target)
            except Exception:
                self.report_failure(selected.target)
                continue
            self.report_success(selected.target)
            return result
        return operation(self._primary)

    def snapshot(self) -> dict[str, Any]:
        """Return replica health and rotation metadata."""

        with self._lock:
            now = self._clock()
            replicas: list[dict[str, Any]] = []
            for state in self._replicas:
                remaining: float | None = None
                if not state.healthy and state.failed_at is not None:
                    remaining = max(0.0, self._cooldown - (now - state.failed_at))
                replicas.append(
                    {
                        "healthy": state.healthy,
                        "failures": state.failures,
                        "successes": state.successes,
                        "retry_in_s": remaining,
                    }
                )
            return {
                "primary": self._primary,
                "replicas": replicas,
                "next_index": self._next_index,
            }


__all__ = [
    "LatencyStats",
    "PostgresHealthChecker",
    "QueryTimer",
    "ReadWriteRouter",
    "SlowQuery",
    "fingerprint_sql",
]
