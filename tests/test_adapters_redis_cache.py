"""Tests for the Redis JSON cache, tags, negative entries, and single-flight."""

from __future__ import annotations

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from flowforge.adapters import (
    NEGATIVE_SENTINEL,
    CacheEntry,
    CacheStats,
    LockTimeoutError,
    RedisCache,
    RedisCacheError,
    RedisLock,
    RedisValidationError,
)
from tests.fake_redis import FakeRedis


class CacheBasicsTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis(now=100.0)
        self.cache = RedisCache(
            self.redis,
            namespace="test",
            ttl_seconds=60,
            negative_ttl_seconds=5,
            clock=lambda: self.redis._now(),
        )

    def test_set_and_get_dict_uses_json(self):
        self.cache.set("user", {"id": 1, "name": "Ada"})
        self.assertEqual(self.redis.get("test:cache:user"), '{"id":1,"name":"Ada"}')
        self.assertEqual(self.cache.get("user"), {"id": 1, "name": "Ada"})

    def test_set_and_get_list(self):
        self.cache.set("items", [1, "two", None])
        self.assertEqual(self.cache.get("items"), [1, "two", None])

    def test_set_and_get_scalars(self):
        self.cache.set("n", 42)
        self.cache.set("flag", False)
        self.cache.set("empty", "")
        self.assertEqual(self.cache.get("n"), 42)
        self.assertIs(self.cache.get("flag"), False)
        self.assertEqual(self.cache.get("empty"), "")

    def test_get_missing_returns_default(self):
        marker = object()
        self.assertIs(self.cache.get("missing", marker), marker)
        self.assertIsNone(self.cache.get("missing"))

    def test_set_uses_millisecond_ttl(self):
        self.cache.set("key", "v", ttl_seconds=2.5)
        self.assertEqual(self.redis.pttl("test:cache:key"), 2500)

    def test_ttl_expiry(self):
        self.cache.set("key", "v", ttl_seconds=1)
        self.assertEqual(self.cache.get("key"), "v")
        self.redis.now += 1.1
        self.assertIsNone(self.cache.get("key"))

    def test_override_ttl(self):
        self.cache.set("key", "v", ttl_seconds=10)
        self.assertEqual(self.redis.pttl("test:cache:key"), 10000)

    def test_default_ttl_is_positive(self):
        with self.assertRaises(RedisValidationError):
            RedisCache(self.redis, ttl_seconds=0)

    def test_delete_removes_key(self):
        self.cache.set("key", "v")
        self.assertEqual(self.cache.delete("key"), 1)
        self.assertEqual(self.cache.delete("key"), 0)
        self.assertIsNone(self.cache.get("key"))

    def test_contains_does_not_update_stats(self):
        self.cache.set("key", "v")
        self.assertTrue(self.cache.contains("key"))
        self.assertFalse(self.cache.contains("other"))
        self.assertEqual(self.cache.stats(), CacheStats(0, 0, 0))

    def test_get_entry_miss_hit_negative(self):
        self.assertEqual(self.cache.get_entry("x"), CacheEntry(False, None, False))
        self.cache.set("x", 1)
        self.assertEqual(self.cache.get_entry("x"), CacheEntry(True, 1, False))
        self.cache.set_negative("y")
        self.assertEqual(self.cache.get_entry("y"), CacheEntry(True, None, True))

    def test_invalid_json_raises_cache_error(self):
        self.redis.set("test:cache:bad", "{not-json")
        with self.assertRaises(RedisCacheError):
            self.cache.get("bad")

    def test_unserializable_value_raises_cache_error(self):
        with self.assertRaises(RedisCacheError):
            self.cache.set("bad", {"x": object()})

    def test_non_finite_number_raises_cache_error(self):
        with self.assertRaises(RedisCacheError):
            self.cache.set("bad", float("nan"))

    def test_set_failure_raises_cache_error(self):
        class RejectingRedis(FakeRedis):
            def set(self, *args, **kwargs):
                return False

        with self.assertRaises(RedisCacheError):
            RedisCache(RejectingRedis()).set("key", 1)

    def test_cache_constructor_validation(self):
        with self.assertRaises(RedisValidationError):
            RedisCache(None)  # type: ignore[arg-type]
        with self.assertRaises(RedisValidationError):
            RedisCache(self.redis, namespace="bad namespace")
        with self.assertRaises(RedisValidationError):
            RedisCache(self.redis, negative_ttl_seconds=-1)
        with self.assertRaises(RedisValidationError):
            RedisCache(self.redis, clock="bad")  # type: ignore[arg-type]

    def test_invalid_key_is_rejected(self):
        with self.assertRaises(RedisValidationError):
            self.cache.set("bad:key", 1)

    def test_stats_tracks_hits_and_misses(self):
        self.assertIsNone(self.cache.get("missing"))
        self.cache.set("key", 1)
        self.assertEqual(self.cache.get("key"), 1)
        self.assertEqual(self.cache.get("key"), 1)
        self.assertEqual(self.cache.stats(), CacheStats(2, 1, 0))

    def test_reset_stats_returns_snapshot(self):
        self.cache.get("missing")
        snapshot = self.cache.reset_stats()
        self.assertEqual(snapshot, CacheStats(0, 1, 0))
        self.assertEqual(self.cache.stats(), CacheStats(0, 0, 0))

    def test_repr_namespace_is_available(self):
        cache = RedisCache(FakeRedis(), namespace="tenant")
        self.assertEqual(cache._namespace.namespace, "tenant")


class CacheNegativeTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis(now=50)
        self.cache = RedisCache(
            self.redis,
            namespace="test",
            negative_ttl_seconds=2,
            clock=lambda: self.redis._now(),
        )

    def test_set_negative_stores_sentinel_with_short_ttl(self):
        self.cache.set_negative("missing")
        self.assertEqual(self.redis.get("test:cache:missing"), NEGATIVE_SENTINEL)
        self.assertEqual(self.redis.pttl("test:cache:missing"), 2000)
        self.assertTrue(self.cache.is_negative("missing"))
        self.assertEqual(self.cache.get("missing"), None)

    def test_negative_entry_expires_quickly(self):
        self.cache.set_negative("missing")
        self.redis.now += 2.1
        self.assertFalse(self.cache.is_negative("missing"))
        self.assertFalse(self.cache.contains("missing"))

    def test_get_or_load_caches_none_negatively(self):
        calls = []

        def loader():
            calls.append(1)
            return None

        self.assertIsNone(self.cache.get_or_load("missing", loader))
        self.assertIsNone(self.cache.get_or_load("missing", loader))
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.cache.is_negative("missing"))
        self.assertEqual(self.cache.stats().loads, 1)

    def test_get_or_load_cache_none_false(self):
        calls = []
        self.cache.get_or_load("x", lambda: calls.append(1), cache_none=False)
        self.assertFalse(self.cache.contains("x"))
        self.assertIsNone(self.cache.get("x"))
        self.assertEqual(calls, [1])

    def test_negative_ttl_zero_disables_negative_cache(self):
        cache = RedisCache(self.redis, negative_ttl_seconds=0)
        cache.set_negative("x")
        self.assertFalse(cache.contains("x"))

    def test_explicit_negative_ttl_override(self):
        self.cache.set_negative("x", ttl_seconds=7)
        self.assertEqual(self.redis.pttl("test:cache:x"), 7000)

    def test_negative_cache_hit_counts_as_hit(self):
        self.cache.set_negative("x")
        self.assertIsNone(self.cache.get("x"))
        self.assertEqual(self.cache.stats(), CacheStats(1, 0, 0))


class CacheTagTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.cache = RedisCache(self.redis, namespace="test")

    def test_set_indexes_tags(self):
        self.cache.set("a", 1, tags=("users", "active"))
        self.assertEqual(self.redis.smembers("test:cache-tag:users"), {"test:cache:a"})
        self.assertEqual(self.redis.smembers("test:cache-tag:active"), {"test:cache:a"})

    def test_invalidate_tag_deletes_member_keys_and_set(self):
        self.cache.set("a", 1, tags=("users",))
        self.cache.set("b", 2, tags=("users",))
        self.assertEqual(self.cache.invalidate_tag("users"), 2)
        self.assertIsNone(self.cache.get("a"))
        self.assertIsNone(self.cache.get("b"))
        self.assertEqual(self.redis.smembers("test:cache-tag:users"), set())

    def test_invalidate_tag_does_not_delete_other_tags_keys(self):
        self.cache.set("a", 1, tags=("users",))
        self.cache.set("b", 2, tags=("orders",))
        self.cache.invalidate_tag("users")
        self.assertIsNone(self.cache.get("a"))
        self.assertEqual(self.cache.get("b"), 2)

    def test_invalidate_missing_tag_returns_zero(self):
        self.assertEqual(self.cache.invalidate_tag("missing"), 0)

    def test_negative_entry_can_have_tags(self):
        self.cache.set_negative("a", tags=("users",))
        self.cache.invalidate_tag("users")
        self.assertFalse(self.cache.contains("a"))

    def test_invalid_tag_rejected(self):
        with self.assertRaises(RedisValidationError):
            self.cache.set("a", 1, tags=("bad tag",))
        with self.assertRaises(RedisValidationError):
            self.cache.invalidate_tag("bad:tag")

    def test_empty_tag_rejected(self):
        with self.assertRaises(RedisValidationError):
            self.cache.set("a", 1, tags=("",))


class CacheLoadTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis(now=10)
        self.cache = RedisCache(
            self.redis,
            namespace="test",
            ttl_seconds=30,
            clock=lambda: self.redis._now(),
        )

    def test_get_or_load_populates_cache(self):
        calls = []

        def loader():
            calls.append(1)
            return {"value": 7}

        self.assertEqual(self.cache.get_or_load("item", loader), {"value": 7})
        self.assertEqual(self.cache.get_or_load("item", loader), {"value": 7})
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.cache.stats(), CacheStats(1, 1, 1))

    def test_get_or_load_uses_tags_and_ttl(self):
        self.cache.get_or_load("item", lambda: 1, ttl_seconds=9, tags=("g",))
        self.assertEqual(self.redis.pttl("test:cache:item"), 9000)
        self.assertEqual(self.redis.smembers("test:cache-tag:g"), {"test:cache:item"})

    def test_get_or_load_propagates_and_cleans_failed_flight(self):
        calls = []

        def loader():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("transient")
            return "ok"

        with self.assertRaisesRegex(RuntimeError, "transient"):
            self.cache.get_or_load("item", loader)
        self.assertEqual(self.cache.get_or_load("item", loader), "ok")
        self.assertEqual(len(calls), 2)

    def test_load_failure_does_not_cache(self):
        with self.assertRaises(RuntimeError):
            self.cache.get_or_load("item", lambda: (_ for _ in ()).throw(RuntimeError("x")))
        self.assertFalse(self.cache.contains("item"))

    def test_single_flight_concurrent_threads_call_loader_once(self):
        calls = []
        started = threading.Event()
        release = threading.Event()

        def loader():
            calls.append(1)
            started.set()
            release.wait(timeout=2)
            return {"loaded": True}

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(self.cache.get_or_load, "slow", loader) for _ in range(8)]
            self.assertTrue(started.wait(timeout=2))
            time.sleep(0.02)
            release.set()
            results = [future.result(timeout=2) for future in futures]
        self.assertEqual(results, [{"loaded": True}] * 8)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.cache.stats().loads, 1)

    def test_follower_receives_leader_error(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def loader():
            calls.append(1)
            started.set()
            release.wait(timeout=2)
            raise ValueError("bad data")

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.cache.get_or_load, "bad", loader)
            self.assertTrue(started.wait(timeout=2))
            second = pool.submit(self.cache.get_or_load, "bad", loader)
            time.sleep(0.02)
            release.set()
            with self.assertRaises(ValueError):
                first.result(timeout=2)
            with self.assertRaises(ValueError):
                second.result(timeout=2)
        self.assertEqual(len(calls), 1)

    def test_distributed_lock_serializes_loader_and_rechecks_cache(self):
        lock = RedisLock(self.redis, namespace="test", wait_timeout=0)
        calls = []

        def loader():
            calls.append(1)
            return "computed"

        self.assertEqual(
            self.cache.get_or_load("x", loader, distributed_lock=lock),
            "computed",
        )
        self.assertEqual(
            self.cache.get_or_load("x", loader, distributed_lock=lock),
            "computed",
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.redis.scripts), 1)  # second call skips lock on hit

    def test_distributed_lock_skips_loader_when_peer_populates(self):
        cache = self.cache

        class PeerLock:
            def acquire(self, key, *, wait_timeout=0):
                cache.set(key, "from-peer")
                raise LockTimeoutError("peer won")

        calls = []
        result = self.cache.get_or_load(
            "shared",
            lambda: calls.append(1) or "local",
            distributed_lock=PeerLock(),  # type: ignore[arg-type]
        )
        self.assertEqual(result, "from-peer")
        self.assertEqual(calls, [])

    def test_lock_timeout_rechecks_cache_without_loading(self):
        class FailingLock:
            def acquire(self, key, *, wait_timeout=0):
                raise LockTimeoutError("busy")

        self.cache.set("x", "from-peer")
        calls = []
        result = self.cache.get_or_load(
            "x",
            lambda: calls.append(1),
            distributed_lock=FailingLock(),  # type: ignore[arg-type]
        )
        self.assertEqual(result, "from-peer")
        self.assertEqual(calls, [])

    def test_lock_timeout_without_cache_loads_locally(self):
        class FailingLock:
            def acquire(self, key, *, wait_timeout=0):
                raise LockTimeoutError("busy")

        calls = []
        result = self.cache.get_or_load(
            "x",
            lambda: calls.append(1) or "local",
            distributed_lock=FailingLock(),  # type: ignore[arg-type]
        )
        self.assertEqual(result, "local")
        self.assertEqual(calls, [1])

    def test_lock_is_released_even_if_loader_fails(self):
        lock = RedisLock(self.redis, namespace="test", wait_timeout=0)
        with self.assertRaises(RuntimeError):
            self.cache.get_or_load(
                "x",
                lambda: (_ for _ in ()).throw(RuntimeError("boom")),
                distributed_lock=lock,
            )
        self.assertIsNone(self.redis.get("test:lock:x"))

    def test_get_or_load_validates_loader_and_lock(self):
        with self.assertRaises(RedisValidationError):
            self.cache.get_or_load("x", None)  # type: ignore[arg-type]
        with self.assertRaises(RedisValidationError):
            self.cache.get_or_load("x", lambda: 1, distributed_lock=object())  # type: ignore[arg-type]
        with self.assertRaises(RedisValidationError):
            self.cache.get_or_load("x", lambda: 1, ttl_seconds=0)
        with self.assertRaises(RedisValidationError):
            self.cache.get_or_load("x", lambda: 1, lock_wait_timeout=-1)


if __name__ == "__main__":
    unittest.main()
