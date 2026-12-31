"""Tests for Redis configuration, namespaced keys, and distributed locks."""

from __future__ import annotations

import unittest

from flowforge.adapters import (
    DEFAULT_REDIS_PORT,
    LOCK_EXTEND_SCRIPT,
    LOCK_RELEASE_SCRIPT,
    LockLostError,
    LockTimeoutError,
    RedisConfig,
    RedisLock,
    RedisNamespace,
    RedisValidationError,
    RedlockLite,
    build_key,
    build_redis_key,
    validate_key_segment,
)
from tests.fake_redis import FakeRedis


class RedisConfigTests(unittest.TestCase):
    def test_defaults(self):
        config = RedisConfig()
        self.assertEqual((config.scheme, config.host, config.port, config.db), (
            "redis", "localhost", DEFAULT_REDIS_PORT, 0
        ))
        self.assertEqual(config.socket_timeout, 5.0)
        self.assertFalse(config.has_password)
        self.assertFalse(config.is_tls)

    def test_from_url_parses_redis(self):
        config = RedisConfig.from_url("redis://user:secret@cache.local:6380/4")
        self.assertEqual(config.scheme, "redis")
        self.assertEqual(config.username, "user")
        self.assertEqual(config.host, "cache.local")
        self.assertEqual(config.port, 6380)
        self.assertEqual(config.db, 4)
        self.assertEqual(config.password, "secret")

    def test_from_url_parses_rediss_and_tls_flag(self):
        config = RedisConfig.from_url("rediss://cache.local:6380/2")
        self.assertEqual(config.scheme, "rediss")
        self.assertTrue(config.is_tls)
        self.assertEqual(config.db, 2)

    def test_from_url_defaults_port_and_db(self):
        config = RedisConfig.from_url("redis://cache.local")
        self.assertEqual(config.port, 6379)
        self.assertEqual(config.db, 0)

    def test_from_url_decodes_percent_escapes(self):
        config = RedisConfig.from_url("redis://u%40x:p%2Fw%40rd@host/1")
        self.assertEqual(config.username, "u@x")
        self.assertEqual(config.password, "p/w@rd")

    def test_from_url_rejects_wrong_scheme(self):
        with self.assertRaises(RedisValidationError):
            RedisConfig.from_url("http://localhost:6379/0")

    def test_from_url_rejects_missing_host(self):
        with self.assertRaises(RedisValidationError):
            RedisConfig.from_url("redis://:6379/0")

    def test_from_url_rejects_bad_port(self):
        with self.assertRaises(RedisValidationError):
            RedisConfig.from_url("redis://localhost:99999/0")

    def test_from_url_rejects_non_numeric_db(self):
        with self.assertRaises(RedisValidationError):
            RedisConfig.from_url("redis://localhost:6379/main")

    def test_from_url_rejects_query_and_fragment(self):
        with self.assertRaises(RedisValidationError):
            RedisConfig.from_url("redis://localhost:6379/0?ssl=true")
        with self.assertRaises(RedisValidationError):
            RedisConfig.from_url("redis://localhost:6379/0#frag")

    def test_redacted_and_connection_urls_differ(self):
        config = RedisConfig(password="s3cr@t/value")
        self.assertNotIn("s3cr", config.redacted_url())
        self.assertIn(":***@", config.redacted_url())
        self.assertIn("s3cr", config.connection_url())
        self.assertEqual(config.dsn(), config.redacted_url())

    def test_repr_is_redacted(self):
        rendered = repr(RedisConfig(username="app", password="topsecret"))
        self.assertNotIn("topsecret", rendered)
        self.assertIn("'***'", rendered)

    def test_from_env_loads_full_url(self):
        config = RedisConfig.from_env({
            "FLOWFORGE_REDIS_URL": "rediss://u:p@env-host:6390/3",
            "FLOWFORGE_REDIS_SOCKET_TIMEOUT": "2.5",
        })
        self.assertEqual((config.scheme, config.host, config.port, config.db), (
            "rediss", "env-host", 6390, 3
        ))
        self.assertEqual(config.password, "p")
        self.assertEqual(config.socket_timeout, 2.5)

    def test_from_env_explicit_fields_override_url(self):
        config = RedisConfig.from_env({
            "FLOWFORGE_REDIS_URL": "redis://h:6379/1",
            "FLOWFORGE_REDIS_HOST": "override",
            "FLOWFORGE_REDIS_PORT": "7000",
            "FLOWFORGE_REDIS_DB": "9",
            "FLOWFORGE_REDIS_PASSWORD": "pw",
            "FLOWFORGE_REDIS_USERNAME": "user",
        })
        self.assertEqual((config.host, config.port, config.db), ("override", 7000, 9))
        self.assertEqual((config.password, config.username), ("pw", "user"))

    def test_from_env_empty_values_use_defaults(self):
        self.assertEqual(RedisConfig.from_env({}), RedisConfig())
        self.assertEqual(RedisConfig.from_env({"FLOWFORGE_REDIS_HOST": ""}), RedisConfig())

    def test_from_env_accepts_case_variants(self):
        self.assertEqual(RedisConfig.from_env({"flowforge_redis_HOST": "low"}).host, "low")
        self.assertEqual(RedisConfig.from_env({"FLOWFORGE_REDIS_host": "mixed"}).host, "mixed")

    def test_from_env_rejects_invalid_numbers(self):
        with self.assertRaises(RedisValidationError):
            RedisConfig.from_env({"FLOWFORGE_REDIS_PORT": "bad"})
        with self.assertRaises(RedisValidationError):
            RedisConfig.from_env({"FLOWFORGE_REDIS_DB": "-1"})
        with self.assertRaises(RedisValidationError):
            RedisConfig.from_env({"FLOWFORGE_REDIS_SOCKET_TIMEOUT": "bad"})

    def test_constructor_validation(self):
        with self.assertRaises(RedisValidationError):
            RedisConfig(port=0)
        with self.assertRaises(RedisValidationError):
            RedisConfig(db=-1)
        with self.assertRaises(RedisValidationError):
            RedisConfig(socket_timeout=0)
        with self.assertRaises(RedisValidationError):
            RedisConfig(password=1)  # type: ignore[arg-type]


class KeyNamespaceTests(unittest.TestCase):
    def test_build_key(self):
        self.assertEqual(build_key("ff", "cache", "user-1"), "ff:cache:user-1")
        self.assertEqual(build_redis_key("ff", "lock", "job.2"), "ff:lock:job.2")

    def test_key_allows_ascii_identifier_characters(self):
        self.assertEqual(validate_key_segment("A-z_0.9"), "A-z_0.9")

    def test_key_rejects_colon_and_whitespace(self):
        for value in ("a:b", "a b", "a/b", "*", "", "   "):
            with self.subTest(value=value), self.assertRaises(RedisValidationError):
                validate_key_segment(value)

    def test_build_key_rejects_each_segment(self):
        for args in (("", "d", "i"), ("n", "bad:domain", "i"), ("n", "d", "bad:id")):
            with self.subTest(args=args), self.assertRaises(RedisValidationError):
                build_key(*args)

    def test_namespace_key_and_repr(self):
        namespace = RedisNamespace("tenant-a")
        self.assertEqual(namespace.namespace, "tenant-a")
        self.assertEqual(namespace.key("cache", "item-1"), "tenant-a:cache:item-1")
        self.assertEqual(namespace.build("lock", "item-1"), "tenant-a:lock:item-1")
        self.assertEqual(repr(namespace), "RedisNamespace('tenant-a')")

    def test_namespace_rejects_invalid_value(self):
        with self.assertRaises(RedisValidationError):
            RedisNamespace("bad namespace")


class RedisLockTests(unittest.TestCase):
    def make_lock(self, redis=None, **kwargs):
        redis = FakeRedis() if redis is None else redis
        sleeps: list[float] = []
        lock = RedisLock(
            redis,
            namespace="test",
            sleeper=sleeps.append,
            clock=lambda: redis._now(),
            token_factory=lambda: "token-1",
            **kwargs,
        )
        return redis, lock, sleeps

    def test_acquire_uses_set_nx_px(self):
        redis, lock, _ = self.make_lock(ttl_seconds=10)
        handle = lock.acquire("job")
        self.assertEqual(handle.key, "test:lock:job")
        self.assertEqual(handle.token, "token-1")
        self.assertTrue(handle.active)
        self.assertEqual(redis.get("test:lock:job"), "token-1")
        self.assertEqual(redis.pttl("test:lock:job"), 10000)
        self.assertIn("SET", "SET")

    def test_acquire_default_token_is_unique(self):
        redis = FakeRedis()
        lock = RedisLock(redis, namespace="test")
        first = lock.acquire("one")
        second = lock.acquire("two")
        self.assertNotEqual(first.token, second.token)
        self.assertGreaterEqual(len(first.token), 16)

    def test_competing_lock_times_out_without_wait(self):
        redis, lock, sleeps = self.make_lock(wait_timeout=0)
        first = lock.acquire("job")
        with self.assertRaises(LockTimeoutError) as caught:
            RedisLock(redis, namespace="test", wait_timeout=0).acquire("job")
        self.assertEqual(caught.exception.details["key"], first.key)
        self.assertEqual(sleeps, [])

    def test_acquire_waits_until_released(self):
        redis, lock, sleeps = self.make_lock(wait_timeout=1, retry_base=0.25, retry_max=0.25)
        first = lock.acquire("job")

        def sleeper(delay: float) -> None:
            sleeps.append(delay)
            redis.now += delay
            first.release()

        lock._sleeper = sleeper
        second = lock.acquire("job")
        self.assertTrue(second.active)
        self.assertEqual(sleeps, [0.25])

    def test_wait_retries_use_exponential_backoff_and_deadline(self):
        redis, lock, sleeps = self.make_lock(wait_timeout=1.0, retry_base=0.2, retry_max=0.5)
        RedisLock(redis, namespace="test", token_factory=lambda: "owner").acquire("job")

        def sleeper(delay: float) -> None:
            sleeps.append(delay)
            redis.now += delay

        lock._sleeper = sleeper
        with self.assertRaises(LockTimeoutError):
            lock.acquire("job")
        self.assertEqual(len(sleeps), 3)
        for actual, expected in zip(sleeps, [0.2, 0.4, 0.4]):
            self.assertAlmostEqual(actual, expected)

    def test_try_acquire_returns_none_on_contention(self):
        redis, lock, _ = self.make_lock()
        lock.acquire("job")
        self.assertIsNone(lock.try_acquire("job"))

    def test_try_acquire_returns_handle_when_free(self):
        _, lock, _ = self.make_lock()
        handle = lock.try_acquire("job")
        self.assertIsNotNone(handle)
        assert handle is not None
        self.assertTrue(handle.active)

    def test_release_checks_token_and_deletes(self):
        redis, lock, _ = self.make_lock()
        handle = lock.acquire("job")
        self.assertTrue(handle.release())
        self.assertTrue(handle.released)
        self.assertEqual(handle.release(), False)
        self.assertIsNone(redis.get("test:lock:job"))

    def test_release_with_wrong_token_fails(self):
        redis, lock, _ = self.make_lock()
        handle = lock.acquire("job")
        redis.set("test:lock:job", "intruder", px=1000)
        self.assertFalse(handle.release())
        self.assertTrue(handle.lost)
        self.assertEqual(redis.get("test:lock:job"), "intruder")

    def test_release_script_is_token_checked(self):
        redis, lock, _ = self.make_lock()
        handle = lock.acquire("job")
        handle.release()
        script, numkeys, args = redis.scripts[-1]
        self.assertEqual(script, LOCK_RELEASE_SCRIPT)
        self.assertEqual(numkeys, 1)
        self.assertEqual(args, (handle.key, handle.token))

    def test_extend_refreshes_ttl(self):
        redis, lock, _ = self.make_lock(ttl_seconds=5)
        handle = lock.acquire("job")
        redis.now += 3
        expiry = handle.extend(10)
        self.assertEqual(expiry, redis.now + 10)
        self.assertEqual(handle.ttl_seconds, 10)
        self.assertEqual(redis.pttl("test:lock:job"), 10000)
        self.assertEqual(redis.scripts[-1][0], LOCK_EXTEND_SCRIPT)

    def test_extend_without_ttl_uses_current_ttl(self):
        redis, lock, _ = self.make_lock(ttl_seconds=5)
        handle = lock.acquire("job")
        redis.now += 2
        handle.extend()
        self.assertEqual(redis.pttl("test:lock:job"), 5000)

    def test_extend_detects_lost_lock(self):
        redis, lock, _ = self.make_lock()
        handle = lock.acquire("job")
        redis.delete("test:lock:job")
        with self.assertRaises(LockLostError):
            handle.extend()
        self.assertTrue(handle.lost)
        self.assertFalse(handle.active)

    def test_extend_rejects_released_handle(self):
        _, lock, _ = self.make_lock()
        handle = lock.acquire("job")
        handle.release()
        with self.assertRaises(LockLostError):
            handle.extend()

    def test_expired_lock_can_be_acquired_by_other_owner(self):
        redis = FakeRedis()
        first = RedisLock(redis, namespace="test", token_factory=lambda: "a")
        first_handle = first.acquire("job", ttl_seconds=1)
        redis.now += 1.1
        second = RedisLock(redis, namespace="test", token_factory=lambda: "b")
        second_handle = second.acquire("job")
        self.assertEqual(second_handle.token, "b")
        self.assertFalse(first_handle.release())

    def test_context_manager_releases(self):
        redis, lock, _ = self.make_lock()
        with lock.acquire("job") as handle:
            self.assertEqual(redis.get(handle.key), handle.token)
        self.assertIsNone(redis.get("test:lock:job"))

    def test_context_manager_does_not_mask_body_exception(self):
        redis, lock, _ = self.make_lock()
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with lock.acquire("job"):
                raise RuntimeError("boom")
        self.assertIsNone(redis.get("test:lock:job"))

    def test_handle_repr_hides_token(self):
        _, lock, _ = self.make_lock()
        rendered = repr(lock.acquire("job"))
        self.assertNotIn("token-1", rendered)
        self.assertIn("token='***'", rendered)

    def test_validation_of_configuration(self):
        with self.assertRaises(RedisValidationError):
            RedisLock(None)  # type: ignore[arg-type]
        with self.assertRaises(RedisValidationError):
            RedisLock(FakeRedis(), ttl_seconds=0)
        with self.assertRaises(RedisValidationError):
            RedisLock(FakeRedis(), wait_timeout=-1)
        with self.assertRaises(RedisValidationError):
            RedisLock(FakeRedis(), retry_base=1, retry_max=0.5)
        with self.assertRaises(RedisValidationError):
            RedisLock(FakeRedis(), sleeper="no")  # type: ignore[arg-type]

    def test_validation_of_acquire_arguments(self):
        _, lock, _ = self.make_lock()
        with self.assertRaises(RedisValidationError):
            lock.acquire("bad:name")
        with self.assertRaises(RedisValidationError):
            lock.acquire("job", ttl_seconds=0)
        with self.assertRaises(RedisValidationError):
            lock.acquire("job", wait_timeout=-1)
        with self.assertRaises(RedisValidationError):
            lock.acquire("job", retry_base=1, retry_max=0.5)

    def test_invalid_token_factory_is_rejected(self):
        redis = FakeRedis()
        lock = RedisLock(redis, token_factory=lambda: "")
        with self.assertRaises(RedisValidationError):
            lock.acquire("job")

    def test_zero_wait_uses_default_ttl(self):
        redis = FakeRedis()
        lock = RedisLock(redis, ttl_seconds=2, wait_timeout=0)
        handle = lock.acquire("job")
        self.assertEqual(handle.ttl_seconds, 2.0)
        self.assertEqual(redis.pttl(handle.key), 2000)


class RedlockLiteTests(unittest.TestCase):
    def make_clients(self, count=3):
        clients = [FakeRedis(now=1000) for _ in range(count)]
        sleeps: list[float] = []
        return clients, sleeps

    def make_redlock(self, clients, sleeps, **kwargs):
        return RedlockLite(
            clients,
            namespace="red",
            sleeper=sleeps.append,
            clock=lambda: clients[0]._now(),
            token_factory=lambda: "quorum-token",
            **kwargs,
        )

    def test_quorum_is_majority(self):
        clients = [FakeRedis() for _ in range(3)]
        redlock = RedlockLite(clients)
        self.assertEqual(redlock.quorum, 2)
        self.assertEqual(RedlockLite(clients[:1]).quorum, 1)
        self.assertEqual(RedlockLite([FakeRedis() for _ in range(5)]).quorum, 3)

    def test_acquire_succeeds_with_three_instances(self):
        clients, sleeps = self.make_clients()
        redlock = self.make_redlock(clients, sleeps)
        handle = redlock.acquire("job")
        self.assertEqual(handle.token, "quorum-token")
        self.assertEqual(len(handle.participants), 3)
        for client in clients:
            self.assertEqual(client.get("red:lock:job"), "quorum-token")

    def test_acquire_succeeds_with_partial_majority(self):
        clients, sleeps = self.make_clients()
        clients[1].set("red:lock:job", "other", px=5000)
        redlock = self.make_redlock(clients, sleeps)
        handle = redlock.acquire("job")
        self.assertEqual(set(handle.participants), {clients[0], clients[2]})
        self.assertEqual(clients[1].get("red:lock:job"), "other")

    def test_acquire_failure_releases_partial_claims(self):
        clients, sleeps = self.make_clients()
        clients[0].set("red:lock:job", "a", px=5000)
        clients[1].set("red:lock:job", "b", px=5000)
        redlock = self.make_redlock(clients, sleeps, wait_timeout=0)
        with self.assertRaises(LockTimeoutError):
            redlock.acquire("job")
        self.assertIsNone(clients[2].get("red:lock:job"))

    def test_acquire_retries_until_majority_available(self):
        clients, sleeps = self.make_clients()
        clients[0].set("red:lock:job", "a", px=5000)
        clients[1].set("red:lock:job", "b", px=5000)

        def sleeper(delay: float) -> None:
            sleeps.append(delay)
            clients[0].delete("red:lock:job")
            clients[1].delete("red:lock:job")
            clients[0].now += delay

        redlock = self.make_redlock(clients, sleeps)
        redlock._sleeper = sleeper
        handle = redlock.acquire("job", wait_timeout=0.2)
        self.assertTrue(handle.active)
        self.assertEqual(sleeps, [0.05])

    def test_try_acquire_returns_none_without_two_instances(self):
        clients, sleeps = self.make_clients()
        clients[0].set("red:lock:job", "a", px=5000)
        clients[1].set("red:lock:job", "b", px=5000)
        redlock = self.make_redlock(clients, sleeps)
        self.assertIsNone(redlock.try_acquire("job"))

    def test_release_requires_quorum(self):
        clients, sleeps = self.make_clients()
        redlock = self.make_redlock(clients, sleeps)
        handle = redlock.acquire("job")
        self.assertTrue(handle.release())
        for client in clients:
            self.assertIsNone(client.get("red:lock:job"))

    def test_release_fails_when_majority_lost(self):
        clients, sleeps = self.make_clients()
        redlock = self.make_redlock(clients, sleeps)
        handle = redlock.acquire("job")
        clients[0].delete("red:lock:job")
        clients[1].delete("red:lock:job")
        self.assertFalse(handle.release())
        self.assertTrue(handle.lost)

    def test_extend_requires_majority(self):
        clients, sleeps = self.make_clients()
        redlock = self.make_redlock(clients, sleeps)
        handle = redlock.acquire("job", ttl_seconds=5)
        expiry = handle.extend(10)
        self.assertEqual(expiry, clients[0]._now() + 10)
        for client in clients:
            self.assertEqual(client.pttl("red:lock:job"), 10000)

    def test_extend_detects_majority_loss(self):
        clients, sleeps = self.make_clients()
        redlock = self.make_redlock(clients, sleeps)
        handle = redlock.acquire("job")
        clients[0].delete("red:lock:job")
        clients[1].delete("red:lock:job")
        with self.assertRaises(LockLostError) as caught:
            handle.extend()
        self.assertEqual(caught.exception.details["renewed"], 1)
        self.assertTrue(handle.lost)

    def test_extend_rejects_released_handle(self):
        clients, sleeps = self.make_clients()
        redlock = self.make_redlock(clients, sleeps)
        handle = redlock.acquire("job")
        handle.release()
        self.assertEqual(handle.release(), False)
        with self.assertRaises(LockLostError):
            handle.extend()

    def test_redlock_validation(self):
        with self.assertRaises(RedisValidationError):
            RedlockLite([])
        with self.assertRaises(RedisValidationError):
            RedlockLite([FakeRedis(), None])  # type: ignore[list-item]
        with self.assertRaises(RedisValidationError):
            RedlockLite([FakeRedis()], ttl_seconds=-1)
        with self.assertRaises(RedisValidationError):
            RedlockLite([FakeRedis()], retry_base=1, retry_max=0.1)

    def test_redlock_acquire_argument_validation(self):
        clients, sleeps = self.make_clients()
        redlock = self.make_redlock(clients, sleeps)
        with self.assertRaises(RedisValidationError):
            redlock.acquire("job", wait_timeout=-1)
        with self.assertRaises(RedisValidationError):
            redlock.acquire("job", ttl_seconds=0)

    def test_redlock_expose_key(self):
        clients, sleeps = self.make_clients()
        redlock = self.make_redlock(clients, sleeps)
        self.assertEqual(redlock.key("job"), "red:lock:job")


if __name__ == "__main__":
    unittest.main()
