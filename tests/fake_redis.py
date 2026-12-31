"""In-memory Redis test double shared by the Redis adapter test modules."""

from __future__ import annotations

import json
from collections.abc import Mapping


class FakeRedis:
    """Small Redis double with injectable clock and script dispatch.

    It implements the command subset used by the production adapters and
    emulates the Lua scripts by their ``flowforge:`` identifiers. Atomic
    multi-key rate-limit and idempotency transitions are applied only after
    all preconditions pass, mirroring Redis Lua execution.
    """

    def __init__(self, *, clock=None, now: float = 1000.0) -> None:
        self.now = float(now)
        self._clock = clock or (lambda: self.now)
        self.values: dict[str, object] = {}
        self.expires_at: dict[str, float] = {}
        self.sets: dict[str, set[str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.published: list[tuple[str, str]] = []
        self.subscriptions: list[tuple[str, ...]] = []
        self.psubscriptions: list[tuple[str, ...]] = []
        self.scripts: list[tuple[str, int, tuple[object, ...]]] = []

    def _now(self) -> float:
        return float(self._clock())

    def _purge(self, key: str) -> None:
        expired = self.expires_at.get(key)
        if expired is not None and self._now() >= expired:
            self.values.pop(key, None)
            self.expires_at.pop(key, None)

    def get(self, name: str):
        self._purge(name)
        return self.values.get(name)

    def set(
        self,
        name: str,
        value: str,
        *,
        nx: bool = False,
        xx: bool = False,
        ex: int | None = None,
        px: int | None = None,
    ):
        self._purge(name)
        exists = name in self.values
        if nx and exists:
            return False
        if xx and not exists:
            return False
        self.values[name] = value
        if px is not None:
            self.expires_at[name] = self._now() + px / 1000.0
        elif ex is not None:
            self.expires_at[name] = self._now() + ex
        else:
            self.expires_at.pop(name, None)
        return True

    def delete(self, *names: str) -> int:
        removed = 0
        for name in names:
            self._purge(name)
            for storage in (self.values, self.expires_at, self.sets, self.zsets):
                if name in storage:
                    del storage[name]
                    if storage is self.values or storage is self.sets or storage is self.zsets:
                        removed += 1
        return removed

    def incr(self, name: str, amount: int = 1) -> int:
        self._purge(name)
        current = int(self.values.get(name, 0) or 0)
        updated = current + amount
        self.values[name] = str(updated)
        return updated

    def expire(self, name: str, time: int) -> bool:
        self._purge(name)
        if name not in self.values:
            return False
        self.expires_at[name] = self._now() + time
        return True

    def pttl(self, name: str) -> int:
        self._purge(name)
        if name not in self.values:
            return -2
        if name not in self.expires_at:
            return -1
        return max(0, int((self.expires_at[name] - self._now()) * 1000))

    def sadd(self, name: str, *values: str) -> int:
        members = self.sets.setdefault(name, set())
        before = len(members)
        members.update(str(value) for value in values)
        return len(members) - before

    def smembers(self, name: str) -> set[str]:
        return set(self.sets.get(name, set()))

    def srem(self, name: str, *values: str) -> int:
        members = self.sets.get(name)
        if not members:
            return 0
        before = len(members)
        for value in values:
            members.discard(str(value))
        if not members:
            self.sets.pop(name, None)
        return before - len(members)

    def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return sum(1 for channels in self.subscriptions if channel in channels)

    def subscribe(self, *channels: str):
        self.subscriptions.append(tuple(channels))
        return iter(())

    def psubscribe(self, *patterns: str):
        self.psubscriptions.append(tuple(patterns))
        return iter(())

    def eval(self, script: str, numkeys: int, *keys_and_args):
        self.scripts.append((script, numkeys, keys_and_args))
        keys = keys_and_args[:numkeys]
        args = keys_and_args[numkeys:]
        if "flowforge:lock:release" in script:
            if self.get(keys[0]) == str(args[0]):
                return self.delete(keys[0])
            return 0
        if "flowforge:lock:extend" in script:
            if self.get(keys[0]) != str(args[0]):
                return 0
            if keys[0] not in self.values:
                return 0
            self.expires_at[keys[0]] = self._now() + int(args[1]) / 1000.0
            return 1
        if "flowforge:ratelimit:fixed" in script:
            return self._fixed_window(keys, args)
        if "flowforge:ratelimit:sliding" in script:
            return self._sliding_window(keys, args)
        if "flowforge:ratelimit:multi-fixed" in script:
            return self._multi_fixed(keys, args)
        if "flowforge:ratelimit:multi-sliding" in script:
            return self._multi_sliding(keys, args)
        if "flowforge:idempotency:claim" in script:
            return self._idempotency_claim(keys, args)
        if "flowforge:idempotency:complete" in script:
            return self._idempotency_complete(keys, args)
        if "flowforge:idempotency:fail" in script:
            return self._idempotency_fail(keys, args)
        raise AssertionError(f"unknown script: {script[:80]!r}")

    def _fixed_window(self, keys, args):
        limit, window_ms, cost = int(args[0]), int(args[1]), int(args[2])
        key = keys[0]
        self._purge(key)
        current = int(self.values.get(key, 0) or 0)
        ttl = self.pttl(key)
        if current + cost > limit:
            return [0, 0, ttl if ttl >= 0 else window_ms]
        updated = self.incr(key, cost)
        if updated == cost or ttl < 0:
            self.expires_at[key] = self._now() + window_ms / 1000.0
            ttl = window_ms
        return [1, limit - updated, ttl]

    def _sliding_window(self, keys, args):
        limit, window_ms, cost, now_ms, nonce = (
            int(args[0]), int(args[1]), int(args[2]), int(args[3]), str(args[4])
        )
        key = keys[0]
        scores = self.zsets.setdefault(key, {})
        start = now_ms - window_ms
        for member in list(scores):
            if scores[member] <= start:
                del scores[member]
        count = len(scores)
        if count + cost > limit:
            oldest = min(scores.values()) if scores else None
            reset_ms = window_ms if oldest is None else max(1, int(oldest + window_ms - now_ms))
            return [0, 0, reset_ms]
        for offset in range(1, cost + 1):
            scores[f"{nonce}:{offset}"] = float(now_ms)
        self.expires_at[key] = self._now() + window_ms / 1000.0
        oldest = min(scores.values()) if scores else now_ms
        reset_ms = max(1, int(oldest + window_ms - now_ms))
        return [1, limit - count - cost, reset_ms]

    def _multi_fixed(self, keys, args):
        cost, window_ms = int(args[0]), int(args[1])
        ttls = []
        for index, key in enumerate(keys):
            self._purge(key)
            ttls.append(self.pttl(key))
        currents = [int(self.values.get(key, 0) or 0) for key in keys]
        for index, key in enumerate(keys):
            limit = int(args[2 + index])
            current = currents[index]
            if current + cost > limit:
                result = [0, index + 1, 0]
                for other in range(len(keys)):
                    other_limit = int(args[2 + other])
                    other_ttl = ttls[other]
                    if other_ttl < 0:
                        other_ttl = window_ms
                    result.extend([
                        max(0, other_limit - currents[other] - cost),
                        other_ttl,
                    ])
                return result
        result = [1, 0, 0]
        for index, key in enumerate(keys):
            limit = int(args[2 + index])
            updated = self.incr(key, cost)
            if updated == cost or ttls[index] < 0:
                self.expires_at[key] = self._now() + window_ms / 1000.0
                ttls[index] = window_ms
            result.extend([limit - updated, ttls[index]])
        return result

    def _multi_sliding(self, keys, args):
        cost, window_ms, now_ms, nonce = (
            int(args[0]), int(args[1]), int(args[2]), str(args[3])
        )
        start = now_ms - window_ms
        counts = []
        for index, key in enumerate(keys):
            scores = self.zsets.setdefault(key, {})
            for member in list(scores):
                if scores[member] <= start:
                    del scores[member]
            counts.append(len(scores))
        for index, key in enumerate(keys):
            limit = int(args[4 + index])
            if counts[index] + cost > limit:
                result = [0, index + 1, 0]
                for other, other_key in enumerate(keys):
                    other_scores = self.zsets.setdefault(other_key, {})
                    oldest = min(other_scores.values()) if other_scores else None
                    reset_ms = (
                        window_ms
                        if oldest is None
                        else max(1, int(oldest + window_ms - now_ms))
                    )
                    other_limit = int(args[4 + other])
                    result.extend([
                        max(0, other_limit - counts[other] - cost),
                        reset_ms,
                    ])
                return result
        result = [1, 0, 0]
        for index, key in enumerate(keys):
            scores = self.zsets.setdefault(key, {})
            for offset in range(1, cost + 1):
                scores[f"{nonce}:{index}:{offset}"] = float(now_ms)
            self.expires_at[key] = self._now() + window_ms / 1000.0
            oldest = min(scores.values()) if scores else None
            reset_ms = window_ms if oldest is None else max(1, int(oldest + window_ms - now_ms))
            limit = int(args[4 + index])
            result.extend([
                max(0, limit - counts[index] - cost),
                reset_ms,
            ])
        return result

    def _load_record(self, key):
        raw = self.get(key)
        return None if raw is None else json.loads(raw)

    def _idempotency_claim(self, keys, args):
        key = keys[0]
        fingerprint, lease, new_raw, ttl_ms, now_ms = args
        record = self._load_record(key)
        now_ms = float(now_ms)
        if record is None:
            self.set(key, new_raw, px=int(ttl_ms))
            return [1, new_raw, now_ms]
        if record.get("fingerprint") != fingerprint:
            return [4, json.dumps(record), now_ms]
        if record.get("state") == "completed":
            return [3, json.dumps(record), now_ms]
        if record.get("state") == "in_progress" and float(record.get("expires_at", 0)) > now_ms:
            return [2, json.dumps(record), now_ms]
        self.set(key, new_raw, px=int(ttl_ms))
        return [1, new_raw, now_ms]

    def _idempotency_complete(self, keys, args):
        key = keys[0]
        lease, body_raw, ttl_ms, now_ms, status, expires_ms = args
        record = self._load_record(key)
        if record is None:
            return [0, "", float(now_ms)]
        if record.get("state") == "completed":
            return [3, json.dumps(record), float(now_ms)]
        if record.get("lease") != lease:
            return [2, json.dumps(record), float(now_ms)]
        record.update(
            state="completed",
            lease="",
            status=int(status),
            body=json.loads(body_raw),
            updated_at=float(now_ms),
            expires_at=float(expires_ms),
        )
        encoded = json.dumps(record)
        self.set(key, encoded, px=int(ttl_ms))
        return [1, encoded, float(now_ms)]

    def _idempotency_fail(self, keys, args):
        key = keys[0]
        lease = args[0]
        now = float(args[1])
        record = self._load_record(key)
        if record is None:
            return [0, "", now]
        if record.get("state") == "completed":
            return [3, json.dumps(record), now]
        if record.get("lease") != lease:
            return [2, json.dumps(record), now]
        self.delete(key)
        return [1, "", now]


FakeRedisClient = FakeRedis


__all__ = ["FakeRedis", "FakeRedisClient"]
