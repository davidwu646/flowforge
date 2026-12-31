"""Distributed Redis locks using token-checked Lua scripts.

The implementation supports both a single Redis instance and a Redlock-lite
majority configuration. All client operations are injected through the
duck-typed :class:`~flowforge.adapters.redis_client.RedisClient` protocol.
"""

from __future__ import annotations

import math
import time
import uuid
from collections.abc import Callable, Sequence
from typing import Any

from .errors import LockLostError, LockTimeoutError, RedisValidationError
from .redis_client import RedisClient, RedisNamespace, validate_key_segment

DEFAULT_LOCK_TTL_SECONDS = 30.0
DEFAULT_LOCK_WAIT_TIMEOUT = 5.0
DEFAULT_LOCK_RETRY_BASE = 0.05
DEFAULT_LOCK_RETRY_MAX = 0.5

# KEYS[1] = lock key, ARGV[1] = owner token
LOCK_RELEASE_SCRIPT = """-- flowforge:lock:release
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

# KEYS[1] = lock key, ARGV[1] = owner token, ARGV[2] = ttl milliseconds
LOCK_EXTEND_SCRIPT = """-- flowforge:lock:extend
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""

Clock = Callable[[], float]
Sleeper = Callable[[float], None]
TokenFactory = Callable[[], str]


def _positive_float(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RedisValidationError(
            f"{field_name} must be a positive number",
            details={"field": field_name, "value": repr(value)},
        )
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise RedisValidationError(
            f"{field_name} must be a positive finite number",
            details={"field": field_name, "value": repr(value)},
        )
    return result


def _non_negative_float(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RedisValidationError(
            f"{field_name} must be a non-negative number",
            details={"field": field_name, "value": repr(value)},
        )
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise RedisValidationError(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value": repr(value)},
        )
    return result


def _ttl_ms(ttl_seconds: float) -> int:
    return max(1, math.ceil(ttl_seconds * 1000))


def _as_int(raw: Any) -> int:
    if raw is None:
        return 0
    if isinstance(raw, bytes):
        raw = raw.decode("ascii")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise RedisValidationError(
            "Redis Lua script returned a non-integer result",
            details={"result": repr(raw)},
        ) from exc


def _resolve_namespace(namespace: str | RedisNamespace) -> RedisNamespace:
    if isinstance(namespace, RedisNamespace):
        return namespace
    return RedisNamespace(namespace)


class LockHandle:
    """Opaque ownership handle returned by lock acquisition."""

    __slots__ = (
        "_owner",
        "_participants",
        "_acquired_at",
        "_expires_at",
        "_released",
        "_lost",
        "key",
        "token",
        "ttl_seconds",
    )

    def __init__(
        self,
        owner: RedisLock | RedlockLite,
        key: str,
        token: str,
        acquired_at: float,
        ttl_seconds: float,
        participants: tuple[RedisClient, ...] | None = None,
    ) -> None:
        self._owner = owner
        self._participants = participants
        self._acquired_at = acquired_at
        self._expires_at = acquired_at + ttl_seconds
        self._released = False
        self._lost = False
        self.key = key
        self.token = token
        self.ttl_seconds = ttl_seconds

    @property
    def acquired_at(self) -> float:
        return self._acquired_at

    @property
    def expires_at(self) -> float:
        return self._expires_at

    @property
    def released(self) -> bool:
        return self._released

    @property
    def lost(self) -> bool:
        return self._lost

    @property
    def active(self) -> bool:
        return not self._released and not self._lost

    @property
    def participants(self) -> tuple[RedisClient, ...]:
        if self._participants is not None:
            return self._participants
        return (self._owner._client,)  # type: ignore[union-attr]

    def extend(self, ttl_seconds: float | None = None) -> float:
        """Renew the lock and return the new expiry timestamp."""

        result = self._owner._extend_handle(self, ttl_seconds)
        self._expires_at = result
        return result

    def release(self) -> bool:
        """Release the lock if this handle still owns it."""

        return self._owner._release_handle(self)

    def __enter__(self) -> LockHandle:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.release()

    def __repr__(self) -> str:
        return (
            "LockHandle("
            f"key={self.key!r}, token='***', ttl_seconds={self.ttl_seconds!r}, "
            f"released={self._released!r}, lost={self._lost!r})"
        )


class RedisLock:
    """Single-instance distributed lock backed by ``SET NX PX``."""

    def __init__(
        self,
        client: RedisClient,
        *,
        namespace: str | RedisNamespace = "flowforge",
        domain: str = "lock",
        ttl_seconds: float = DEFAULT_LOCK_TTL_SECONDS,
        wait_timeout: float = DEFAULT_LOCK_WAIT_TIMEOUT,
        retry_base: float = DEFAULT_LOCK_RETRY_BASE,
        retry_max: float = DEFAULT_LOCK_RETRY_MAX,
        sleeper: Sleeper | None = None,
        clock: Clock | None = None,
        token_factory: TokenFactory | None = None,
    ) -> None:
        if client is None:
            raise RedisValidationError("client must not be None")
        self._client = client
        self._namespace = _resolve_namespace(namespace)
        self._domain = validate_key_segment(domain, field_name="domain")
        self.ttl_seconds = _positive_float(ttl_seconds, field_name="ttl_seconds")
        self.wait_timeout = _non_negative_float(wait_timeout, field_name="wait_timeout")
        self.retry_base = _positive_float(retry_base, field_name="retry_base")
        self.retry_max = _positive_float(retry_max, field_name="retry_max")
        if self.retry_max < self.retry_base:
            raise RedisValidationError("retry_max must be >= retry_base")
        if sleeper is not None and not callable(sleeper):
            raise RedisValidationError("sleeper must be callable or None")
        if clock is not None and not callable(clock):
            raise RedisValidationError("clock must be callable or None")
        if token_factory is not None and not callable(token_factory):
            raise RedisValidationError("token_factory must be callable or None")
        self._sleeper: Sleeper = time.sleep if sleeper is None else sleeper
        self._clock: Clock = time.monotonic if clock is None else clock
        self._token_factory: TokenFactory = (
            (lambda: uuid.uuid4().hex) if token_factory is None else token_factory
        )

    def key(self, name: str) -> str:
        return self._namespace.key(self._domain, name)

    def acquire(
        self,
        name: str,
        *,
        ttl_seconds: float | None = None,
        wait_timeout: float | None = None,
        retry_base: float | None = None,
        retry_max: float | None = None,
    ) -> LockHandle:
        """Acquire *name*, retrying with capped exponential backoff."""

        key = self.key(name)
        ttl = self.ttl_seconds if ttl_seconds is None else _positive_float(
            ttl_seconds, field_name="ttl_seconds"
        )
        timeout = self.wait_timeout if wait_timeout is None else _non_negative_float(
            wait_timeout, field_name="wait_timeout"
        )
        base = self.retry_base if retry_base is None else _positive_float(
            retry_base, field_name="retry_base"
        )
        maximum = self.retry_max if retry_max is None else _positive_float(
            retry_max, field_name="retry_max"
        )
        if maximum < base:
            raise RedisValidationError("retry_max must be >= retry_base")
        token = self._token_factory()
        if not isinstance(token, str) or not token:
            raise RedisValidationError("token_factory must return a non-empty string")
        deadline = self._clock() + timeout
        attempt = 0
        while True:
            acquired_at = self._clock()
            if self._client.set(key, token, nx=True, px=_ttl_ms(ttl)):
                return LockHandle(self, key, token, acquired_at, ttl)
            if timeout == 0.0:
                raise LockTimeoutError(
                    f"Timed out acquiring Redis lock {key!r}",
                    details={"key": key, "wait_timeout": timeout},
                )
            now = self._clock()
            remaining = deadline - now
            if remaining <= 0:
                raise LockTimeoutError(
                    f"Timed out acquiring Redis lock {key!r}",
                    details={"key": key, "wait_timeout": timeout, "attempts": attempt + 1},
                )
            delay = min(maximum, base * (2**min(attempt, 20)), remaining)
            self._sleeper(delay)
            attempt += 1

    def _extend_handle(self, handle: LockHandle, ttl_seconds: float | None) -> float:
        if handle.released:
            raise LockLostError(
                "Cannot extend a released Redis lock",
                details={"key": handle.key},
            )
        ttl = handle.ttl_seconds if ttl_seconds is None else _positive_float(
            ttl_seconds, field_name="ttl_seconds"
        )
        result = _as_int(
            self._client.eval(
                LOCK_EXTEND_SCRIPT,
                1,
                handle.key,
                handle.token,
                _ttl_ms(ttl),
            )
        )
        if result == 0:
            handle._lost = True
            raise LockLostError(
                "Redis lock ownership was lost before extend",
                details={"key": handle.key},
            )
        handle.ttl_seconds = ttl
        return self._clock() + ttl

    def _release_handle(self, handle: LockHandle) -> bool:
        if handle.released:
            return False
        result = _as_int(
            self._client.eval(LOCK_RELEASE_SCRIPT, 1, handle.key, handle.token)
        )
        handle._released = True
        if result == 0:
            handle._lost = True
            return False
        return True

    def try_acquire(self, name: str, *, ttl_seconds: float | None = None) -> LockHandle | None:
        """Acquire once without waiting, returning ``None`` on contention."""

        try:
            return self.acquire(name, ttl_seconds=ttl_seconds, wait_timeout=0.0)
        except LockTimeoutError:
            return None


class RedlockLite:
    """Majority-quorum lock across multiple independent Redis clients."""

    def __init__(
        self,
        clients: Sequence[RedisClient],
        *,
        namespace: str | RedisNamespace = "flowforge",
        domain: str = "lock",
        ttl_seconds: float = DEFAULT_LOCK_TTL_SECONDS,
        wait_timeout: float = DEFAULT_LOCK_WAIT_TIMEOUT,
        retry_base: float = DEFAULT_LOCK_RETRY_BASE,
        retry_max: float = DEFAULT_LOCK_RETRY_MAX,
        sleeper: Sleeper | None = None,
        clock: Clock | None = None,
        token_factory: TokenFactory | None = None,
    ) -> None:
        instances = tuple(clients)
        if not instances:
            raise RedisValidationError("clients must contain at least one Redis client")
        if any(client is None for client in instances):
            raise RedisValidationError("clients must not contain None")
        self._clients = instances
        self._namespace = _resolve_namespace(namespace)
        self._domain = validate_key_segment(domain, field_name="domain")
        self.ttl_seconds = _positive_float(ttl_seconds, field_name="ttl_seconds")
        self.wait_timeout = _non_negative_float(wait_timeout, field_name="wait_timeout")
        self.retry_base = _positive_float(retry_base, field_name="retry_base")
        self.retry_max = _positive_float(retry_max, field_name="retry_max")
        if self.retry_max < self.retry_base:
            raise RedisValidationError("retry_max must be >= retry_base")
        if sleeper is not None and not callable(sleeper):
            raise RedisValidationError("sleeper must be callable or None")
        if clock is not None and not callable(clock):
            raise RedisValidationError("clock must be callable or None")
        if token_factory is not None and not callable(token_factory):
            raise RedisValidationError("token_factory must be callable or None")
        self._sleeper: Sleeper = time.sleep if sleeper is None else sleeper
        self._clock: Clock = time.monotonic if clock is None else clock
        self._token_factory: TokenFactory = (
            (lambda: uuid.uuid4().hex) if token_factory is None else token_factory
        )

    @property
    def quorum(self) -> int:
        return len(self._clients) // 2 + 1

    def key(self, name: str) -> str:
        return self._namespace.key(self._domain, name)

    def _release_clients(self, clients: Sequence[RedisClient], key: str, token: str) -> int:
        released = 0
        for client in clients:
            released += _as_int(client.eval(LOCK_RELEASE_SCRIPT, 1, key, token))
        return released

    def acquire(
        self,
        name: str,
        *,
        ttl_seconds: float | None = None,
        wait_timeout: float | None = None,
        retry_base: float | None = None,
        retry_max: float | None = None,
    ) -> LockHandle:
        """Acquire a majority quorum of clients, otherwise retry or raise."""

        key = self.key(name)
        ttl = self.ttl_seconds if ttl_seconds is None else _positive_float(
            ttl_seconds, field_name="ttl_seconds"
        )
        timeout = self.wait_timeout if wait_timeout is None else _non_negative_float(
            wait_timeout, field_name="wait_timeout"
        )
        base = self.retry_base if retry_base is None else _positive_float(
            retry_base, field_name="retry_base"
        )
        maximum = self.retry_max if retry_max is None else _positive_float(
            retry_max, field_name="retry_max"
        )
        if maximum < base:
            raise RedisValidationError("retry_max must be >= retry_base")
        token = self._token_factory()
        if not isinstance(token, str) or not token:
            raise RedisValidationError("token_factory must return a non-empty string")
        deadline = self._clock() + timeout
        attempt = 0
        while True:
            acquired_at = self._clock()
            participants: list[RedisClient] = []
            for client in self._clients:
                if client.set(key, token, nx=True, px=_ttl_ms(ttl)):
                    participants.append(client)
            if len(participants) >= self.quorum:
                return LockHandle(
                    self,
                    key,
                    token,
                    acquired_at,
                    ttl,
                    participants=tuple(participants),
                )
            self._release_clients(participants, key, token)
            if timeout == 0.0:
                raise LockTimeoutError(
                    f"Timed out acquiring Redlock quorum for {key!r}",
                    details={"key": key, "quorum": self.quorum},
                )
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise LockTimeoutError(
                    f"Timed out acquiring Redlock quorum for {key!r}",
                    details={
                        "key": key,
                        "quorum": self.quorum,
                        "attempts": attempt + 1,
                    },
                )
            self._sleeper(min(maximum, base * (2**min(attempt, 20)), remaining))
            attempt += 1

    def _extend_handle(self, handle: LockHandle, ttl_seconds: float | None) -> float:
        if handle.released:
            raise LockLostError(
                "Cannot extend a released Redlock",
                details={"key": handle.key},
            )
        ttl = handle.ttl_seconds if ttl_seconds is None else _positive_float(
            ttl_seconds, field_name="ttl_seconds"
        )
        renewed = 0
        for client in self._clients:
            renewed += _as_int(
                client.eval(
                    LOCK_EXTEND_SCRIPT,
                    1,
                    handle.key,
                    handle.token,
                    _ttl_ms(ttl),
                )
            )
        if renewed < self.quorum:
            handle._lost = True
            raise LockLostError(
                "Redlock quorum was lost before extend",
                details={"key": handle.key, "quorum": self.quorum, "renewed": renewed},
            )
        handle.ttl_seconds = ttl
        return self._clock() + ttl

    def _release_handle(self, handle: LockHandle) -> bool:
        if handle.released:
            return False
        released = self._release_clients(self._clients, handle.key, handle.token)
        handle._released = True
        if released < self.quorum:
            handle._lost = True
            return False
        return True

    def try_acquire(self, name: str, *, ttl_seconds: float | None = None) -> LockHandle | None:
        try:
            return self.acquire(name, ttl_seconds=ttl_seconds, wait_timeout=0.0)
        except LockTimeoutError:
            return None


__all__ = [
    "DEFAULT_LOCK_RETRY_BASE",
    "DEFAULT_LOCK_RETRY_MAX",
    "DEFAULT_LOCK_TTL_SECONDS",
    "DEFAULT_LOCK_WAIT_TIMEOUT",
    "LOCK_EXTEND_SCRIPT",
    "LOCK_RELEASE_SCRIPT",
    "LockHandle",
    "RedlockLite",
    "RedisLock",
]
