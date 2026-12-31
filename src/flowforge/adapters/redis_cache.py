"""JSON cache layer with single-flight loading and tag invalidation."""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from .errors import LockTimeoutError, RedisCacheError, RedisValidationError
from .redis_client import RedisClient, RedisNamespace, validate_key_segment
from .redis_lock import RedisLock

DEFAULT_CACHE_TTL_SECONDS = 300.0
DEFAULT_NEGATIVE_TTL_SECONDS = 30.0
NEGATIVE_SENTINEL = '{"__flowforge_negative_cache__":true}'

Clock = Callable[[], float]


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


def _ttl_ms(value: float) -> int:
    return max(1, math.ceil(value * 1000))


def _decode(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    if isinstance(raw, str):
        return raw
    return str(raw)


def _decode_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    result: list[str] = []
    for item in raw:
        text = _decode(item)
        if text is not None:
            result.append(text)
    return result


@dataclass(frozen=True, slots=True)
class CacheStats:
    """Process-local cache hit, miss, and loader counters."""

    hits: int
    misses: int
    loads: int


@dataclass(frozen=True, slots=True)
class CacheEntry:
    """Result of a cache lookup, preserving negative-cache intent."""

    found: bool
    value: Any = None
    negative: bool = False


class _Flight:
    __slots__ = ("event", "value", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None


class RedisCache:
    """JSON cache with TTLs, negative caching, tags, and local single-flight."""

    def __init__(
        self,
        client: RedisClient,
        *,
        namespace: str | RedisNamespace = "flowforge",
        domain: str = "cache",
        ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        negative_ttl_seconds: float = DEFAULT_NEGATIVE_TTL_SECONDS,
        clock: Clock | None = None,
    ) -> None:
        if client is None:
            raise RedisValidationError("client must not be None")
        self._client = client
        self._namespace = (
            namespace if isinstance(namespace, RedisNamespace) else RedisNamespace(namespace)
        )
        self._domain = validate_key_segment(domain, field_name="domain")
        self._tag_domain = validate_key_segment("cache-tag", field_name="domain")
        self.ttl_seconds = _positive_float(ttl_seconds, field_name="ttl_seconds")
        self.negative_ttl_seconds = _non_negative_float(
            negative_ttl_seconds, field_name="negative_ttl_seconds"
        )
        if clock is not None and not callable(clock):
            raise RedisValidationError("clock must be callable or None")
        self._clock: Clock = clock if clock is not None else (lambda: 0.0)
        self._stats_lock = threading.Lock()
        self._hits = 0
        self._misses = 0
        self._loads = 0
        self._flights_lock = threading.Lock()
        self._flights: dict[str, _Flight] = {}

    def _key(self, key: str) -> str:
        return self._namespace.key(self._domain, key)

    def _tag_key(self, tag: str) -> str:
        return self._namespace.key(self._tag_domain, tag)

    def _record_hit(self) -> None:
        with self._stats_lock:
            self._hits += 1

    def _record_miss(self) -> None:
        with self._stats_lock:
            self._misses += 1

    def _record_load(self) -> None:
        with self._stats_lock:
            self._loads += 1

    def stats(self) -> CacheStats:
        """Return a consistent snapshot of cache counters."""

        with self._stats_lock:
            return CacheStats(hits=self._hits, misses=self._misses, loads=self._loads)

    snapshot = stats

    def reset_stats(self) -> CacheStats:
        """Reset counters and return the previous snapshot."""

        with self._stats_lock:
            previous = CacheStats(hits=self._hits, misses=self._misses, loads=self._loads)
            self._hits = 0
            self._misses = 0
            self._loads = 0
            return previous

    def _encode(self, value: Any) -> str:
        try:
            return json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise RedisCacheError(
                "cache value must be JSON-serializable",
                details={"value_type": type(value).__name__},
            ) from exc

    def _decode(self, raw: Any) -> Any:
        text = _decode(raw)
        if text is None:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise RedisCacheError(
                "cached value is not valid JSON",
                details={"error": str(exc)},
            ) from exc

    def _lookup(self, key: str, *, count: bool) -> CacheEntry:
        storage_key = self._key(key)
        raw = self._client.get(storage_key)
        if raw is None:
            if count:
                self._record_miss()
            return CacheEntry(found=False, value=None, negative=False)
        text = _decode(raw)
        if text == NEGATIVE_SENTINEL:
            if count:
                self._record_hit()
            return CacheEntry(found=True, value=None, negative=True)
        if count:
            self._record_hit()
        return CacheEntry(found=True, value=self._decode(raw), negative=False)

    def get(self, key: str, default: Any = None) -> Any:
        """Look up *key*, returning *default* for a miss or negative entry."""

        entry = self._lookup(key, count=True)
        if not entry.found:
            return default
        return entry.value

    def get_entry(self, key: str) -> CacheEntry:
        """Return a lookup that distinguishes misses from negative entries."""

        return self._lookup(key, count=True)

    def contains(self, key: str) -> bool:
        """Return whether a positive or negative value is currently cached."""

        return self._lookup(key, count=False).found

    def is_negative(self, key: str) -> bool:
        """Return whether *key* currently holds a negative-cache sentinel."""

        return self._lookup(key, count=False).negative

    def _index_tags(self, storage_key: str, tags: Iterable[str]) -> None:
        for candidate in tags:
            if not isinstance(candidate, str) or not candidate.strip():
                raise RedisValidationError(
                    "tag must be a non-empty string",
                    details={"field": "tag", "value": repr(candidate)},
                )
            tag = validate_key_segment(candidate, field_name="tag")
            self._client.sadd(self._tag_key(tag), storage_key)

    def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: float | None = None,
        *,
        tags: Iterable[str] = (),
    ) -> None:
        """Serialize *value* as JSON and store it with a millisecond TTL."""

        ttl = self.ttl_seconds if ttl_seconds is None else _positive_float(
            ttl_seconds, field_name="ttl_seconds"
        )
        storage_key = self._key(key)
        encoded = self._encode(value)
        if not self._client.set(storage_key, encoded, px=_ttl_ms(ttl)):
            raise RedisCacheError(
                "Redis rejected cache write",
                details={"key": storage_key},
            )
        self._index_tags(storage_key, tags)

    def set_negative(
        self,
        key: str,
        ttl_seconds: float | None = None,
        *,
        tags: Iterable[str] = (),
    ) -> None:
        """Store an empty-value sentinel for a short negative-cache TTL."""

        ttl = self.negative_ttl_seconds if ttl_seconds is None else _non_negative_float(
            ttl_seconds, field_name="ttl_seconds"
        )
        if ttl <= 0:
            return
        storage_key = self._key(key)
        if not self._client.set(storage_key, NEGATIVE_SENTINEL, px=_ttl_ms(ttl)):
            raise RedisCacheError(
                "Redis rejected negative cache write",
                details={"key": storage_key},
            )
        self._index_tags(storage_key, tags)

    def delete(self, key: str) -> int:
        """Delete *key* and return the Redis deletion count."""

        raw = self._client.delete(self._key(key))
        if raw is None:
            return 0
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 1 if raw else 0

    def invalidate_tag(self, tag: str) -> int:
        """Delete every key indexed under *tag* and remove the tag set."""

        normalized_tag = validate_key_segment(tag, field_name="tag")
        tag_key = self._tag_key(normalized_tag)
        keys = _decode_list(self._client.smembers(tag_key))
        deleted = 0
        if keys:
            raw = self._client.delete(*keys)
            try:
                deleted = int(raw)
            except (TypeError, ValueError):
                deleted = len(keys) if raw else 0
            if keys:
                self._client.srem(tag_key, *keys)
        self._client.delete(tag_key)
        return deleted

    def get_or_load(
        self,
        key: str,
        loader: Callable[[], Any],
        ttl_seconds: float | None = None,
        *,
        tags: Iterable[str] = (),
        cache_none: bool = True,
        distributed_lock: RedisLock | None = None,
        lock_wait_timeout: float = 0.0,
    ) -> Any:
        """Load *key* once per process using single-flight and optional lock."""

        if not callable(loader):
            raise RedisValidationError("loader must be callable")
        ttl = self.ttl_seconds if ttl_seconds is None else _positive_float(
            ttl_seconds, field_name="ttl_seconds"
        )
        if distributed_lock is not None and not isinstance(distributed_lock, RedisLock):
            missing = not callable(getattr(distributed_lock, "acquire", None))
            if missing:
                raise RedisValidationError(
                    "distributed_lock must expose acquire()",
                    details={"field": "distributed_lock"},
                )
        _non_negative_float(lock_wait_timeout, field_name="lock_wait_timeout")
        storage_key = self._key(key)
        entry = self._lookup(key, count=True)
        if entry.found:
            return entry.value

        with self._flights_lock:
            flight = self._flights.get(storage_key)
            leader = flight is None
            if leader:
                flight = _Flight()
                self._flights[storage_key] = flight

        if not leader:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return flight.value

        lock_handle = None
        assert flight is not None
        try:
            if distributed_lock is not None:
                try:
                    lock_handle = distributed_lock.acquire(
                        key,
                        wait_timeout=lock_wait_timeout,
                    )
                except LockTimeoutError:
                    cached = self._lookup(key, count=False)
                    if cached.found:
                        flight.value = cached.value
                        return flight.value
                if lock_handle is not None:
                    cached = self._lookup(key, count=False)
                    if cached.found:
                        flight.value = cached.value
                        return flight.value
            self._record_load()
            value = loader()
            if value is None:
                if cache_none and self.negative_ttl_seconds > 0:
                    self.set_negative(key, tags=tags)
            else:
                self.set(key, value, ttl_seconds=ttl, tags=tags)
            flight.value = value
            return value
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            if lock_handle is not None:
                lock_handle.release()
            with self._flights_lock:
                if self._flights.get(storage_key) is flight:
                    del self._flights[storage_key]
            flight.event.set()


__all__ = [
    "CacheEntry",
    "CacheStats",
    "DEFAULT_CACHE_TTL_SECONDS",
    "DEFAULT_NEGATIVE_TTL_SECONDS",
    "NEGATIVE_SENTINEL",
    "RedisCache",
]
