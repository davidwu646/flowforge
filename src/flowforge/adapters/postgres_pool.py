"""Bounded DB-API connection pool backed by :class:`queue.Queue`."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from queue import Empty, Full, Queue
from threading import RLock
from typing import Any

from ..persistence.dbapi import DBAPIConnection
from .errors import AdapterConnectionError, AdapterError

ConnectionFactory = Callable[[], DBAPIConnection]
HealthCheck = Callable[[DBAPIConnection], bool]
Clock = Callable[[], float]


@dataclass(frozen=True, slots=True)
class PoolStats:
    """Point-in-time connection pool counters."""

    checked_out: int
    created: int
    discarded: int
    idle: int
    max_size: int
    waiting: int = 0
    closed: bool = False


def _positive_size(value: object, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _non_negative_timeout(value: object, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a non-negative finite number")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{name} must be a non-negative finite number")
    return result


def _close_quietly(connection: object) -> None:
    close = getattr(connection, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


class PostgresConnectionPool:
    """Thread-safe bounded pool for injected PEP 249 connections."""

    def __init__(
        self,
        connection_factory: ConnectionFactory,
        *,
        max_size: int = 10,
        acquire_timeout: float = 5.0,
        clock: Clock = time.monotonic,
        health_check: HealthCheck | None = None,
    ) -> None:
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._factory = connection_factory
        self._max_size = _positive_size(max_size, name="max_size")
        self._acquire_timeout = _non_negative_timeout(
            acquire_timeout,
            name="acquire_timeout",
        )
        self._clock = clock
        self._health_check = health_check or self.check_health
        self._idle: Queue[DBAPIConnection] = Queue(maxsize=self._max_size)
        self._lock = RLock()
        self._checked_out = 0
        self._created = 0
        self._discarded = 0
        self._creating = 0
        self._checking = 0
        self._waiting = 0
        self._closed = False
        self._discard_ids: set[int] = set()

    @property
    def max_size(self) -> int:
        return self._max_size

    @property
    def closed(self) -> bool:
        return self._closed

    def stats(self) -> PoolStats:
        """Return a consistent snapshot of pool counters."""

        with self._lock:
            return PoolStats(
                checked_out=self._checked_out,
                created=self._created,
                discarded=self._discarded,
                idle=self._idle.qsize(),
                max_size=self._max_size,
                waiting=self._waiting,
                closed=self._closed,
            )

    def snapshot(self) -> dict[str, Any]:
        """Return pool counters as a plain mapping for metrics exporters."""

        stats = self.stats()
        return {
            "checked_out": stats.checked_out,
            "created": stats.created,
            "discarded": stats.discarded,
            "idle": stats.idle,
            "max_size": stats.max_size,
            "waiting": stats.waiting,
            "closed": stats.closed,
        }

    def check_health(self, connection: DBAPIConnection) -> bool:
        """Validate a connection with ``SELECT 1`` without propagating errors."""

        cursor: Any = None
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            return True
        except Exception:
            return False
        finally:
            if cursor is not None:
                _close_quietly(cursor)

    def discard(self, connection: DBAPIConnection) -> None:
        """Schedule a checked-out connection for destruction on release."""

        with self._lock:
            self._discard_ids.add(id(connection))

    invalidate = discard

    def _discard_connection(self, connection: DBAPIConnection) -> None:
        _close_quietly(connection)
        with self._lock:
            self._discarded += 1
            self._discard_ids.discard(id(connection))

    def _create_connection(self) -> DBAPIConnection:
        for _ in range(3):
            try:
                connection = self._factory()
            except Exception as exc:
                raise AdapterConnectionError(
                    "Unable to create PostgreSQL connection",
                    operation="create_connection",
                    cause_type=type(exc).__name__,
                ) from exc
            with self._lock:
                self._created += 1
            if self._health_check(connection):
                return connection
            self._discard_connection(connection)
        raise AdapterConnectionError(
            "Unable to create a healthy PostgreSQL connection",
            operation="health_check",
        )

    def _live_connections_locked(self) -> int:
        return (
            self._checked_out
            + self._creating
            + self._checking
            + self._idle.qsize()
        )

    def _pop_or_create(
        self,
        deadline: float,
        timeout: float,
    ) -> tuple[DBAPIConnection | None, bool]:
        while True:
            try:
                candidate = self._idle.get_nowait()
            except Empty:
                candidate = None
            if candidate is not None:
                with self._lock:
                    stale = id(candidate) in self._discard_ids
                    if stale:
                        self._discard_ids.discard(id(candidate))
                        self._discarded += 1
                    else:
                        self._checking += 1
                if stale:
                    _close_quietly(candidate)
                    continue
                return candidate, False

            should_create = False
            with self._lock:
                if self._closed:
                    raise AdapterConnectionError(
                        "Connection pool is closed",
                        operation="acquire",
                    )
                if self._live_connections_locked() < self._max_size:
                    self._creating += 1
                    should_create = True
                    self._waiting += 1
            if should_create:
                try:
                    return self._create_connection(), True
                finally:
                    with self._lock:
                        self._creating -= 1
                        self._waiting -= 1

            remaining = deadline - self._clock()
            if remaining <= 0:
                raise self._timeout_error(timeout)
            with self._lock:
                self._waiting += 1
            try:
                try:
                    candidate = self._idle.get(timeout=remaining)
                except Empty as exc:
                    raise self._timeout_error(timeout) from exc
                with self._lock:
                    self._checking += 1
                return candidate, False
            finally:
                with self._lock:
                    self._waiting -= 1

    def _timeout_error(self, timeout: float) -> AdapterConnectionError:
        return AdapterConnectionError(
            f"Timed out waiting for a PostgreSQL connection after {timeout:g}s",
            operation="acquire",
        )

    @contextmanager
    def acquire(self, timeout: float | None = None) -> Iterator[DBAPIConnection]:
        """Acquire a healthy connection and return it to the pool on exit."""

        effective_timeout = self._acquire_timeout if timeout is None else _non_negative_timeout(
            timeout,
            name="timeout",
        )
        deadline = self._clock() + effective_timeout
        connection: DBAPIConnection | None = None

        while connection is None:
            candidate, newly_created = self._pop_or_create(
                deadline,
                effective_timeout,
            )
            if newly_created:
                connection = candidate
                continue
            assert candidate is not None
            healthy = self._health_check(candidate)
            with self._lock:
                self._checking = max(0, self._checking - 1)
            if healthy:
                connection = candidate
                continue
            self._discard_connection(candidate)

        with self._lock:
            if self._closed:
                self._discarded += 1
                _close_quietly(connection)
                raise AdapterConnectionError(
                    "Connection pool is closed",
                    operation="acquire",
                )
            self._checked_out += 1
            self._discard_ids.discard(id(connection))

        block_error: BaseException | None = None
        try:
            yield connection
        except BaseException as exc:
            block_error = exc
            raise
        finally:
            self._release(connection, block_error=block_error)

    def _release(
        self,
        connection: DBAPIConnection,
        *,
        block_error: BaseException | None,
    ) -> None:
        discard = False
        if block_error is not None:
            try:
                connection.rollback()
            except Exception:
                discard = True
            if isinstance(block_error, AdapterConnectionError):
                discard = True
            elif not isinstance(block_error, AdapterError):
                discard = True

        with self._lock:
            self._checked_out = max(0, self._checked_out - 1)
            if self._closed or id(connection) in self._discard_ids:
                discard = True
            self._discard_ids.discard(id(connection))
            if not discard:
                try:
                    self._idle.put_nowait(connection)
                except Full:
                    discard = True
        if discard:
            self._discard_connection(connection)

    def close(self) -> None:
        """Close all idle connections and reject subsequent acquisitions."""

        with self._lock:
            self._closed = True
        while True:
            try:
                connection = self._idle.get_nowait()
            except Empty:
                break
            _close_quietly(connection)

    def __enter__(self) -> PostgresConnectionPool:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


__all__ = [
    "Clock",
    "ConnectionFactory",
    "HealthCheck",
    "PoolStats",
    "PostgresConnectionPool",
]
