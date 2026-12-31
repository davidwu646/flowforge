"""Distributed fixed-window and sliding-window Redis rate limiting."""

from __future__ import annotations

import math
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .errors import RedisRateLimitError, RedisValidationError
from .redis_client import RedisClient, RedisNamespace, validate_key_segment

DEFAULT_WINDOW_SECONDS = 60.0

Clock = Callable[[], float]

FIXED_WINDOW_SCRIPT = """-- flowforge:ratelimit:fixed:v1
local limit = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local current = tonumber(redis.call('get', KEYS[1]) or '0')
local ttl = redis.call('pttl', KEYS[1])
if current + cost > limit then
    if ttl < 0 then ttl = window_ms end
    return {0, 0, ttl}
end
local updated = redis.call('incrby', KEYS[1], cost)
if updated == cost or ttl < 0 then
    redis.call('pexpire', KEYS[1], window_ms)
    ttl = window_ms
end
if ttl < 0 then ttl = window_ms end
return {1, limit - updated, ttl}
"""

SLIDING_WINDOW_SCRIPT = """-- flowforge:ratelimit:sliding:v1
local limit = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local now_ms = tonumber(ARGV[4])
local nonce = ARGV[5]
local window_start = now_ms - window_ms
redis.call('zremrangebyscore', KEYS[1], '-inf', window_start)
local count = redis.call('zcard', KEYS[1])
if count + cost > limit then
    local oldest = redis.call('zrange', KEYS[1], 0, 0, 'WITHSCORES')
    local reset_after = window_ms
    if oldest[2] then
        reset_after = math.max(1, math.ceil(tonumber(oldest[2]) + window_ms - now_ms))
    end
    return {0, 0, reset_after}
end
for index = 1, cost do
    local member = nonce .. ':' .. tostring(index)
    redis.call('zadd', KEYS[1], now_ms, member)
end
redis.call('pexpire', KEYS[1], window_ms)
local remaining = limit - count - cost
local reset_after = window_ms
if cost > 0 then
    local first = redis.call('zrange', KEYS[1], 0, 0, 'WITHSCORES')
    if first[2] then
        reset_after = math.max(1, math.ceil(tonumber(first[2]) + window_ms - now_ms))
    end
end
return {1, remaining, reset_after}
"""

MULTI_FIXED_WINDOW_SCRIPT = """-- flowforge:ratelimit:multi-fixed:v1
local cost = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local current = {}
local ttl = {}
for index = 1, #KEYS do
    local limit = tonumber(ARGV[index + 2])
    current[index] = tonumber(redis.call('get', KEYS[index]) or '0')
    ttl[index] = redis.call('pttl', KEYS[index])
end
for index = 1, #KEYS do
    local limit = tonumber(ARGV[index + 2])
    if current[index] + cost > limit then
        local result = {0, index, 0}
        for other = 1, #KEYS do
            local other_limit = tonumber(ARGV[other + 2])
            local other_ttl = ttl[other]
            if other_ttl < 0 then other_ttl = window_ms end
            table.insert(result, math.max(0, other_limit - current[other] - cost))
            table.insert(result, other_ttl)
        end
        return result
    end
end
local result = {1, 0, 0}
for index = 1, #KEYS do
    local limit = tonumber(ARGV[index + 2])
    local updated = redis.call('incrby', KEYS[index], cost)
    if updated == cost or ttl[index] < 0 then
        redis.call('pexpire', KEYS[index], window_ms)
        ttl[index] = window_ms
    end
    table.insert(result, limit - updated)
    table.insert(result, ttl[index])
end
return result
"""

MULTI_SLIDING_WINDOW_SCRIPT = """-- flowforge:ratelimit:multi-sliding:v1
local cost = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local now_ms = tonumber(ARGV[3])
local nonce = ARGV[4]
local window_start = now_ms - window_ms
local counts = {}
for index = 1, #KEYS do
    local limit = tonumber(ARGV[index + 4])
    redis.call('zremrangebyscore', KEYS[index], '-inf', window_start)
    counts[index] = tonumber(redis.call('zcard', KEYS[index]) or '0')
end
for index = 1, #KEYS do
    local limit = tonumber(ARGV[index + 4])
    if counts[index] + cost > limit then
        local result = {0, index, 0}
        for other = 1, #KEYS do
            local other_limit = tonumber(ARGV[other + 4])
            local oldest = redis.call('zrange', KEYS[other], 0, 0, 'WITHSCORES')
            local reset_after = window_ms
            if oldest[2] then
                reset_after = math.max(1, math.ceil(tonumber(oldest[2]) + window_ms - now_ms))
            end
            table.insert(result, math.max(0, other_limit - counts[other] - cost))
            table.insert(result, reset_after)
        end
        return result
    end
end
local result = {1, 0, 0}
for index = 1, #KEYS do
    for offset = 1, cost do
        local member = nonce .. ':' .. tostring(index) .. ':' .. tostring(offset)
        redis.call('zadd', KEYS[index], now_ms, member)
    end
    redis.call('pexpire', KEYS[index], window_ms)
    local limit = tonumber(ARGV[index + 4])
    local oldest = redis.call('zrange', KEYS[index], 0, 0, 'WITHSCORES')
    local reset_after = window_ms
    if oldest[2] then
        reset_after = math.max(1, math.ceil(tonumber(oldest[2]) + window_ms - now_ms))
    end
    table.insert(result, limit - counts[index] - cost)
    table.insert(result, reset_after)
end
return result
"""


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


def _positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RedisValidationError(
            f"{field_name} must be a positive integer",
            details={"field": field_name, "value": repr(value)},
        )
    return value


def _as_sequence(raw: Any, *, expected: int) -> list[int]:
    if not isinstance(raw, (list, tuple)) or len(raw) < expected:
        raise RedisRateLimitError(
            "rate-limit Lua script returned an unexpected result",
            details={"result": repr(raw)},
        )
    values: list[int] = []
    for item in raw[:expected]:
        if isinstance(item, bytes):
            item = item.decode("ascii")
        try:
            values.append(int(item))
        except (TypeError, ValueError) as exc:
            raise RedisRateLimitError(
                "rate-limit Lua script returned a non-integer value",
                details={"result": repr(raw)},
            ) from exc
    return values


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    """Single-key distributed rate-limit decision."""

    allowed: bool
    remaining: int
    reset_after: float
    limit: int
    window_seconds: float
    key: str | None = None

    @property
    def reset_after_seconds(self) -> float:
        return self.reset_after


@dataclass(frozen=True, slots=True)
class RateLimitRule:
    """One dimension in a multi-key rate-limit check."""

    key: str
    limit: int
    window_seconds: float | None = None

    def __post_init__(self) -> None:
        validate_key_segment(self.key, field_name="key")
        _positive_int(self.limit, field_name="limit")
        if self.window_seconds is not None:
            _positive_float(self.window_seconds, field_name="window_seconds")


@dataclass(frozen=True, slots=True)
class MultiRateLimitResult:
    """Atomic result for global/user/workflow and other key dimensions."""

    allowed: bool
    results: Mapping[str, RateLimitResult]
    failed_key: str | None = None


class RedisRateLimiter:
    """Redis-backed fixed-window and sliding-window rate limiter."""

    def __init__(
        self,
        client: RedisClient,
        *,
        namespace: str | RedisNamespace = "flowforge",
        domain: str = "ratelimit",
        clock: Clock | None = None,
    ) -> None:
        if client is None:
            raise RedisValidationError("client must not be None")
        self._client = client
        self._namespace = (
            namespace if isinstance(namespace, RedisNamespace) else RedisNamespace(namespace)
        )
        self._domain = validate_key_segment(domain, field_name="domain")
        if clock is not None and not callable(clock):
            raise RedisValidationError("clock must be callable or None")
        self._clock: Clock = time.time if clock is None else clock

    def key(self, name: str) -> str:
        return self._namespace.key(self._domain, name)

    def now_ms(self) -> int:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RedisValidationError("clock must return a number")
        if not math.isfinite(float(value)):
            raise RedisValidationError("clock must return a finite number")
        return max(0, int(float(value) * 1000))

    def check_fixed(
        self,
        key: str,
        limit: int,
        *,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        cost: int = 1,
    ) -> RateLimitResult:
        """Evaluate and update a fixed-window bucket atomically."""

        storage_key = self.key(key)
        normalized_limit = _positive_int(limit, field_name="limit")
        window = _positive_float(window_seconds, field_name="window_seconds")
        normalized_cost = _positive_int(cost, field_name="cost")
        if normalized_cost > normalized_limit:
            raise RedisValidationError("cost must not exceed limit")
        raw = self._client.eval(
            FIXED_WINDOW_SCRIPT,
            1,
            storage_key,
            normalized_limit,
            max(1, math.ceil(window * 1000)),
            normalized_cost,
        )
        allowed, remaining, ttl_ms = _as_sequence(raw, expected=3)
        return RateLimitResult(
            allowed=bool(allowed),
            remaining=max(0, remaining),
            reset_after=max(0.0, ttl_ms / 1000.0),
            limit=normalized_limit,
            window_seconds=window,
            key=storage_key,
        )

    def check_sliding(
        self,
        key: str,
        limit: int,
        *,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        cost: int = 1,
    ) -> RateLimitResult:
        """Evaluate and update a sliding-window sorted-set bucket."""

        storage_key = self.key(key)
        normalized_limit = _positive_int(limit, field_name="limit")
        window = _positive_float(window_seconds, field_name="window_seconds")
        normalized_cost = _positive_int(cost, field_name="cost")
        if normalized_cost > normalized_limit:
            raise RedisValidationError("cost must not exceed limit")
        raw = self._client.eval(
            SLIDING_WINDOW_SCRIPT,
            1,
            storage_key,
            normalized_limit,
            max(1, math.ceil(window * 1000)),
            normalized_cost,
            self.now_ms(),
            uuid.uuid4().hex,
        )
        allowed, remaining, reset_ms = _as_sequence(raw, expected=3)
        return RateLimitResult(
            allowed=bool(allowed),
            remaining=max(0, remaining),
            reset_after=max(0.0, reset_ms / 1000.0),
            limit=normalized_limit,
            window_seconds=window,
            key=storage_key,
        )

    def check(
        self,
        key: str,
        limit: int,
        *,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        cost: int = 1,
        strategy: str = "fixed",
    ) -> RateLimitResult:
        """Dispatch to the requested ``fixed`` or ``sliding`` strategy."""

        normalized_strategy = strategy.strip().lower() if isinstance(strategy, str) else ""
        if normalized_strategy == "fixed":
            return self.check_fixed(
                key,
                limit,
                window_seconds=window_seconds,
                cost=cost,
            )
        if normalized_strategy == "sliding":
            return self.check_sliding(
                key,
                limit,
                window_seconds=window_seconds,
                cost=cost,
            )
        raise RedisValidationError(
            "strategy must be 'fixed' or 'sliding'",
            details={"field": "strategy", "value": repr(strategy)},
        )

    allow = check

    def _normalize_rules(
        self,
        rules: Mapping[str, int] | Sequence[RateLimitRule],
        default_window: float,
    ) -> tuple[list[RateLimitRule], list[str]]:
        if isinstance(rules, Mapping):
            normalized = [
                RateLimitRule(
                    key=key,
                    limit=limit,
                    window_seconds=default_window,
                )
                for key, limit in rules.items()
            ]
        elif isinstance(rules, Sequence) and not isinstance(rules, (str, bytes)):
            normalized = [
                RateLimitRule(
                    key=rule.key,
                    limit=rule.limit,
                    window_seconds=(
                        default_window if rule.window_seconds is None else rule.window_seconds
                    ),
                )
                for rule in rules
                if isinstance(rule, RateLimitRule)
            ]
            if len(normalized) != len(rules):
                raise RedisValidationError("rules must contain RateLimitRule instances")
        else:
            raise RedisValidationError("rules must be a mapping or sequence of RateLimitRule")
        if not normalized:
            raise RedisValidationError("at least one rate-limit rule is required")
        if len({rule.key for rule in normalized}) != len(normalized):
            raise RedisValidationError("rate-limit rule keys must be unique")
        return normalized, [self.key(rule.key) for rule in normalized]

    def check_many(
        self,
        rules: Mapping[str, int] | Sequence[RateLimitRule],
        *,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        cost: int = 1,
        strategy: str = "fixed",
    ) -> MultiRateLimitResult:
        """Atomically validate global, user, workflow, and other dimensions."""

        default_window = _positive_float(window_seconds, field_name="window_seconds")
        normalized_cost = _positive_int(cost, field_name="cost")
        normalized_rules, storage_keys = self._normalize_rules(rules, default_window)
        if any(normalized_cost > rule.limit for rule in normalized_rules):
            raise RedisValidationError("cost must not exceed every rule limit")
        windows = {rule.window_seconds for rule in normalized_rules}
        if len(windows) != 1:
            raise RedisValidationError(
                "check_many requires one shared window_seconds across rules"
            )
        effective_window = next(iter(windows))
        assert effective_window is not None
        window_ms = max(1, math.ceil(effective_window * 1000))
        normalized_strategy = strategy.strip().lower() if isinstance(strategy, str) else ""
        if normalized_strategy == "fixed":
            args: list[Any] = [normalized_cost, window_ms]
            args.extend(rule.limit for rule in normalized_rules)
            raw = self._client.eval(
                MULTI_FIXED_WINDOW_SCRIPT,
                len(storage_keys),
                *storage_keys,
                *args,
            )
            header = _as_sequence(raw, expected=3)
            per_rule = _as_sequence(raw[3:], expected=len(normalized_rules) * 2)
        elif normalized_strategy == "sliding":
            raw = self._client.eval(
                MULTI_SLIDING_WINDOW_SCRIPT,
                len(storage_keys),
                *storage_keys,
                normalized_cost,
                window_ms,
                self.now_ms(),
                uuid.uuid4().hex,
                *(rule.limit for rule in normalized_rules),
            )
            header = _as_sequence(raw, expected=3)
            per_rule = _as_sequence(raw[3:], expected=len(normalized_rules) * 2)
        else:
            raise RedisValidationError(
                "strategy must be 'fixed' or 'sliding'",
                details={"field": "strategy", "value": repr(strategy)},
            )
        allowed, failed_index = header[0], header[1]
        failed_rule = (
            normalized_rules[failed_index - 1]
            if failed_index > 0 and failed_index <= len(normalized_rules)
            else None
        )
        results: dict[str, RateLimitResult] = {}
        for index, rule in enumerate(normalized_rules):
            rule_remaining = per_rule[index * 2]
            reset_ms = per_rule[index * 2 + 1]
            results[rule.key] = RateLimitResult(
                allowed=allowed or rule is not failed_rule,
                remaining=max(0, rule_remaining),
                reset_after=max(0.0, reset_ms / 1000.0),
                limit=rule.limit,
                window_seconds=effective_window,
                key=self.key(rule.key),
            )
        return MultiRateLimitResult(
            allowed=bool(allowed),
            results=results,
            failed_key=None if failed_rule is None else failed_rule.key,
        )


__all__ = [
    "DEFAULT_WINDOW_SECONDS",
    "FIXED_WINDOW_SCRIPT",
    "MULTI_FIXED_WINDOW_SCRIPT",
    "MULTI_SLIDING_WINDOW_SCRIPT",
    "MultiRateLimitResult",
    "RateLimitResult",
    "RateLimitRule",
    "RedisRateLimiter",
    "SLIDING_WINDOW_SCRIPT",
]
