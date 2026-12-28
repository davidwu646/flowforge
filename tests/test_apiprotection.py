"""Standard-library tests for FlowForge API protection primitives."""

from __future__ import annotations

import hashlib
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from flowforge.apiprotection import (
    MAX_FINGERPRINT_LENGTH,
    MAX_KEY_LENGTH,
    MAX_LEASE_LENGTH,
    MAX_SCOPE_LENGTH,
    IdempotencyLeaseError,
    IdempotencyState,
    IdempotencyStore,
    IdempotencyValidationError,
    RateLimitValidationError,
    TokenBucketRateLimiter,
    compute_request_fingerprint,
)

T0 = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)


class FakeFloatClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeDatetimeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class TokenBucketRateLimiterTests(unittest.TestCase):
    def test_exhaustion_refill_cap_and_retry_after(self) -> None:
        clock = FakeFloatClock()
        limiter = TokenBucketRateLimiter(4, 2, clock=clock)

        first = limiter.try_acquire("principal-1", cost=4)
        self.assertTrue(first.allowed)
        self.assertAlmostEqual(first.remaining, 0.0)
        self.assertEqual(first.retry_after_seconds, 0.0)
        self.assertAlmostEqual(first.reset_at, 2.0)

        denied = limiter.try_acquire("principal-1", cost=1)
        self.assertFalse(denied.allowed)
        self.assertAlmostEqual(denied.remaining, 0.0)
        self.assertAlmostEqual(denied.retry_after_seconds, 0.5)
        self.assertAlmostEqual(denied.reset_at, 2.0)

        clock.advance(0.25)
        partial = limiter.try_acquire("principal-1", cost=1)
        self.assertFalse(partial.allowed)
        self.assertAlmostEqual(partial.remaining, 0.5)
        self.assertAlmostEqual(partial.retry_after_seconds, 0.25)

        clock.advance(partial.retry_after_seconds)
        allowed = limiter.try_acquire("principal-1", cost=1)
        self.assertTrue(allowed.allowed)
        self.assertAlmostEqual(allowed.remaining, 0.0)
        self.assertAlmostEqual(allowed.reset_at, 2.5)

        clock.advance(100.0)
        capped = limiter.peek("principal-1", cost=1)
        self.assertTrue(capped.allowed)
        self.assertAlmostEqual(capped.remaining, 4.0)
        self.assertAlmostEqual(capped.reset_at, clock.now)

    def test_multiple_cost_can_never_exceed_capacity(self) -> None:
        limiter = TokenBucketRateLimiter(3, 1, clock=FakeFloatClock())
        result = limiter.try_acquire("principal-1", cost=3)
        self.assertTrue(result.allowed)
        self.assertAlmostEqual(result.remaining, 0.0)
        self.assertEqual(limiter.try_acquire("principal-1", cost=3).retry_after_seconds, 3.0)

    def test_keys_are_isolated(self) -> None:
        limiter = TokenBucketRateLimiter(2, 1, clock=FakeFloatClock())

        self.assertTrue(limiter.try_acquire("alice").allowed)
        self.assertTrue(limiter.try_acquire("alice").allowed)
        self.assertFalse(limiter.try_acquire("alice").allowed)

        bob = limiter.try_acquire("bob")
        self.assertTrue(bob.allowed)
        self.assertAlmostEqual(bob.remaining, 1.0)
        self.assertTrue(limiter.peek("carol").allowed)
        self.assertAlmostEqual(limiter.peek("carol").remaining, 2.0)

    def test_peek_does_not_consume_create_or_refresh_bucket(self) -> None:
        clock = FakeFloatClock()
        limiter = TokenBucketRateLimiter(
            5,
            0.1,
            idle_timeout_seconds=10,
            clock=clock,
        )

        empty_peek = limiter.peek("never-created")
        self.assertTrue(empty_peek.allowed)
        self.assertAlmostEqual(empty_peek.remaining, 5.0)
        self.assertEqual(len(limiter), 0)

        limiter.try_acquire("alice")
        clock.advance(6)
        first_peek = limiter.peek("alice")
        second_peek = limiter.peek("alice")
        self.assertAlmostEqual(first_peek.remaining, 4.6)
        self.assertAlmostEqual(second_peek.remaining, 4.6)
        self.assertEqual(limiter.prune(), 0)

        clock.advance(4)
        self.assertEqual(limiter.prune(), 1)
        self.assertEqual(len(limiter), 0)

    def test_prune_evicts_only_idle_keys_and_recreates_full_bucket(self) -> None:
        clock = FakeFloatClock()
        limiter = TokenBucketRateLimiter(
            3,
            1,
            idle_timeout_seconds=5,
            clock=clock,
        )
        limiter.try_acquire("old")
        clock.advance(2)
        limiter.try_acquire("fresh")
        clock.advance(3)

        self.assertEqual(len(limiter), 2)
        self.assertEqual(limiter.prune(), 1)
        self.assertEqual(len(limiter), 1)
        self.assertEqual(limiter.prune(now=100.0), 1)
        self.assertEqual(len(limiter), 0)

        recreated = limiter.try_acquire("old")
        self.assertTrue(recreated.allowed)
        self.assertAlmostEqual(recreated.remaining, 2.0)

    def test_concurrent_acquire_never_oversubscribes_capacity(self) -> None:
        capacity = 25
        limiter = TokenBucketRateLimiter(capacity, 1, clock=FakeFloatClock(10.0))

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(
                pool.map(
                    lambda _: limiter.try_acquire("principal-1"),
                    range(100),
                )
            )

        allowed = [result for result in results if result.allowed]
        denied = [result for result in results if not result.allowed]
        self.assertEqual(len(allowed), capacity)
        self.assertEqual(len(denied), 100 - capacity)
        self.assertTrue(all(result.remaining >= 0.0 for result in results))
        self.assertAlmostEqual(limiter.peek("principal-1").remaining, 0.0)
        self.assertTrue(
            all(result.retry_after_seconds > 0.0 for result in denied)
        )

    def test_validates_configuration_keys_costs_and_clock(self) -> None:
        invalid_numbers = (0, -1, float("nan"), float("inf"), True, "1")
        for value in invalid_numbers:
            with self.subTest(capacity=value):
                with self.assertRaises(RateLimitValidationError):
                    TokenBucketRateLimiter(value, 1)  # type: ignore[arg-type]
            with self.subTest(refill_rate=value):
                with self.assertRaises(RateLimitValidationError):
                    TokenBucketRateLimiter(1, value)  # type: ignore[arg-type]
            with self.subTest(idle_timeout=value):
                with self.assertRaises(RateLimitValidationError):
                    TokenBucketRateLimiter(1, 1, idle_timeout_seconds=value)  # type: ignore[arg-type]

        with self.assertRaises(RateLimitValidationError):
            TokenBucketRateLimiter(1, 1, clock=123)  # type: ignore[arg-type]

        limiter = TokenBucketRateLimiter(2, 1, clock=FakeFloatClock())
        for key in ("", "   ", 123, "k" * (MAX_KEY_LENGTH + 1)):
            with self.subTest(key=key):
                with self.assertRaises(RateLimitValidationError):
                    limiter.try_acquire(key)  # type: ignore[arg-type]
                with self.assertRaises(RateLimitValidationError):
                    limiter.peek(key)  # type: ignore[arg-type]

        for cost in (0, -1, 2.01, float("nan"), float("inf"), True, "1"):
            with self.subTest(cost=cost):
                with self.assertRaises(RateLimitValidationError):
                    limiter.try_acquire("alice", cost=cost)  # type: ignore[arg-type]
                with self.assertRaises(RateLimitValidationError):
                    limiter.peek("alice", cost=cost)  # type: ignore[arg-type]

        with self.assertRaises(RateLimitValidationError):
            limiter.prune(now=float("nan"))
        with self.assertRaises(RateLimitValidationError):
            limiter.prune(idle_timeout_seconds=0)
        with self.assertRaises(RateLimitValidationError):
            TokenBucketRateLimiter(
                1,
                1,
                clock=lambda: float("nan"),
            ).try_acquire("alice")

        default_limiter = TokenBucketRateLimiter(1, 1)
        self.assertTrue(default_limiter.try_acquire("default-clock").allowed)


class FingerprintTests(unittest.TestCase):
    def test_fingerprint_is_stable_canonical_and_sensitive(self) -> None:
        body = {"z": [1, {"b": True, "a": None}], "a": "value"}
        reordered = {"a": "value", "z": [1, {"a": None, "b": True}]}
        expected_payload = json.dumps(
            {
                "method": "POST",
                "path": "/api/v1/workflows",
                "body": reordered,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        expected = hashlib.sha256(expected_payload).hexdigest()

        fingerprint = compute_request_fingerprint(
            " post ",
            "/api/v1/workflows",
            body,
        )
        self.assertEqual(fingerprint, expected)
        self.assertEqual(len(fingerprint), 64)
        self.assertEqual(
            fingerprint,
            compute_request_fingerprint("POST", "/api/v1/workflows", reordered),
        )
        self.assertNotEqual(
            fingerprint,
            compute_request_fingerprint("PUT", "/api/v1/workflows", body),
        )
        self.assertNotEqual(
            fingerprint,
            compute_request_fingerprint("POST", "/api/v1/other", body),
        )
        self.assertNotEqual(
            fingerprint,
            compute_request_fingerprint(
                "POST",
                "/api/v1/workflows",
                {"a": "changed", "z": [1, {"a": None, "b": True}]},
            ),
        )

    def test_fingerprint_rejects_invalid_request_values(self) -> None:
        with self.assertRaises(IdempotencyValidationError):
            compute_request_fingerprint("", "/api/v1/workflows", {})
        with self.assertRaises(IdempotencyValidationError):
            compute_request_fingerprint("POST", "   ", {})
        for body in (float("nan"), {1: "not-a-string-key"}, object(), [float("inf")]):
            with self.subTest(body=body):
                with self.assertRaises(IdempotencyValidationError):
                    compute_request_fingerprint("POST", "/api/v1/workflows", body)

        circular: list[object] = []
        circular.append(circular)
        with self.assertRaises(IdempotencyValidationError):
            compute_request_fingerprint("POST", "/api/v1/workflows", circular)


class IdempotencyStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeDatetimeClock()
        self.store = IdempotencyStore(ttl_seconds=60, clock=self.clock)

    def test_new_in_progress_and_completed_replay(self) -> None:
        first = self.store.begin("workflows:create", "key-1", "fingerprint-1")
        self.assertEqual(first.state, IdempotencyState.NEW)
        self.assertEqual(first.state.value, "new")
        self.assertIsNotNone(first.lease)
        assert first.lease is not None
        self.assertIsNone(first.status)
        self.assertIsNone(first.body)
        self.assertEqual(first.expires_at, T0 + timedelta(seconds=60))

        self.clock.advance(5)
        in_progress = self.store.begin(
            "workflows:create",
            "key-1",
            "fingerprint-1",
        )
        self.assertEqual(in_progress.state, IdempotencyState.IN_PROGRESS)
        self.assertIsNone(in_progress.lease)
        self.assertAlmostEqual(in_progress.retry_after_seconds or 0.0, 55.0)
        self.assertEqual(in_progress.expires_at, T0 + timedelta(seconds=60))

        self.clock.advance(5)
        completed = self.store.complete(
            "workflows:create",
            "key-1",
            first.lease,
            201,
            {"id": "wf-1", "status": "created"},
        )
        self.assertEqual(completed.state, IdempotencyState.COMPLETED)
        self.assertEqual(completed.status, 201)
        self.assertEqual(completed.response_status, 201)
        self.assertEqual(completed.body, {"id": "wf-1", "status": "created"})
        self.assertEqual(completed.response_body, completed.body)
        self.assertIsNone(completed.lease)
        self.assertEqual(completed.expires_at, T0 + timedelta(seconds=70))

        replay = self.store.begin(
            "workflows:create",
            "key-1",
            "fingerprint-1",
        )
        self.assertEqual(replay.state, IdempotencyState.COMPLETED)
        self.assertIsNone(replay.lease)
        self.assertEqual(replay.status, 201)
        self.assertEqual(replay.body, {"id": "wf-1", "status": "created"})
        self.assertEqual(replay.expires_at, T0 + timedelta(seconds=70))

    def test_completed_body_is_deep_copied_on_write_and_replay(self) -> None:
        begun = self.store.begin("scope", "key", "fp")
        assert begun.lease is not None
        original = {"items": [{"name": "alpha"}], "meta": {"ok": True}}
        completed = self.store.complete(
            "scope",
            "key",
            begun.lease,
            200,
            original,
        )
        original["items"][0]["name"] = "mutated-original"
        completed.body["meta"]["ok"] = False

        first_replay = self.store.begin("scope", "key", "fp")
        self.assertEqual(
            first_replay.body,
            {"items": [{"name": "alpha"}], "meta": {"ok": True}},
        )
        first_replay.body["items"].append({"name": "tampered"})

        second_replay = self.store.begin("scope", "key", "fp")
        self.assertEqual(
            second_replay.body,
            {"items": [{"name": "alpha"}], "meta": {"ok": True}},
        )

    def test_same_key_with_different_fingerprint_conflicts(self) -> None:
        begun = self.store.begin("scope", "key", "fp-a")
        conflict = self.store.begin("scope", "key", "fp-b")
        self.assertEqual(conflict.state, IdempotencyState.CONFLICT)
        self.assertIsNone(conflict.lease)
        self.assertIsNone(conflict.status)
        self.assertIsNone(conflict.body)

        assert begun.lease is not None
        self.store.complete("scope", "key", begun.lease, 200, {"ok": True})
        completed_conflict = self.store.begin("scope", "key", "fp-b")
        self.assertEqual(completed_conflict.state, IdempotencyState.CONFLICT)
        replay = self.store.begin("scope", "key", "fp-a")
        self.assertEqual(replay.state, IdempotencyState.COMPLETED)
        self.assertEqual(replay.body, {"ok": True})

    def test_lease_ownership_fail_release_and_retry(self) -> None:
        begun = self.store.begin("scope", "key", "fp")
        assert begun.lease is not None
        wrong_lease = "not-the-lease"

        with self.assertRaises(IdempotencyLeaseError) as caught:
            self.store.complete("scope", "key", wrong_lease, 200, {})
        self.assertEqual(caught.exception.reason, "lease_mismatch")

        with self.assertRaises(IdempotencyLeaseError) as caught:
            self.store.fail("scope", "key", wrong_lease)
        self.assertEqual(caught.exception.reason, "lease_mismatch")
        self.assertEqual(
            self.store.begin("scope", "key", "fp").state,
            IdempotencyState.IN_PROGRESS,
        )

        self.store.fail("scope", "key", begun.lease)
        self.assertEqual(len(self.store), 0)
        with self.assertRaises(IdempotencyLeaseError) as caught:
            self.store.complete("scope", "key", begun.lease, 200, {})
        self.assertEqual(caught.exception.reason, "record_not_found")

        retry = self.store.begin("scope", "key", "fp")
        self.assertEqual(retry.state, IdempotencyState.NEW)
        self.assertIsNotNone(retry.lease)
        assert retry.lease is not None
        self.assertNotEqual(retry.lease, begun.lease)

        self.store.complete("scope", "key", retry.lease, 204, None)
        with self.assertRaises(IdempotencyLeaseError) as caught:
            self.store.complete("scope", "key", retry.lease, 204, None)
        self.assertEqual(caught.exception.reason, "already_completed")
        with self.assertRaises(IdempotencyLeaseError) as caught:
            self.store.release("scope", "key", retry.lease)
        self.assertEqual(caught.exception.reason, "already_completed")

    def test_release_allows_retry_and_missing_scope_is_rejected(self) -> None:
        begun = self.store.begin("scope-a", "same-key", "fp")
        assert begun.lease is not None
        self.store.release("scope-a", "same-key", begun.lease)

        with self.assertRaises(IdempotencyLeaseError) as caught:
            self.store.release("scope-a", "same-key", begun.lease)
        self.assertEqual(caught.exception.reason, "record_not_found")

        other_scope = self.store.begin("scope-b", "same-key", "fp")
        self.assertEqual(other_scope.state, IdempotencyState.NEW)
        retry = self.store.begin("scope-a", "same-key", "fp")
        self.assertEqual(retry.state, IdempotencyState.NEW)

    def test_ttl_expiry_reuses_keys_and_prune_removes_records(self) -> None:
        first = self.store.begin("scope", "key-a", "fp")
        assert first.lease is not None
        self.clock.advance(60)
        expired_in_progress = self.store.begin("scope", "key-a", "fp")
        self.assertEqual(expired_in_progress.state, IdempotencyState.NEW)
        assert expired_in_progress.lease is not None
        self.store.complete(
            "scope",
            "key-a",
            expired_in_progress.lease,
            200,
            {"version": 1},
        )

        self.clock.advance(59)
        still_completed = self.store.begin("scope", "key-a", "fp")
        self.assertEqual(still_completed.state, IdempotencyState.COMPLETED)
        self.clock.advance(1)
        reused = self.store.begin("scope", "key-a", "fp")
        self.assertEqual(reused.state, IdempotencyState.NEW)
        assert reused.lease is not None
        self.store.complete("scope", "key-a", reused.lease, 200, {"version": 2})

        self.store.begin("scope", "key-b", "fp")
        self.clock.advance(60)
        self.assertEqual(self.store.prune(), 2)
        self.assertEqual(len(self.store), 0)

    def test_concurrent_begin_only_one_caller_gets_new_lease(self) -> None:
        workers = 16
        barrier = threading.Barrier(workers)

        def begin_same(_: int):
            barrier.wait()
            return self.store.begin("scope", "shared-key", "same-fp")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(begin_same, range(workers)))

        new_results = [result for result in results if result.state is IdempotencyState.NEW]
        progress_results = [
            result
            for result in results
            if result.state is IdempotencyState.IN_PROGRESS
        ]
        self.assertEqual(len(new_results), 1)
        self.assertEqual(len(progress_results), workers - 1)
        self.assertEqual(len(self.store), 1)
        winner = new_results[0]
        assert winner.lease is not None
        self.assertTrue(all(result.lease is None for result in progress_results))
        self.store.complete("scope", "shared-key", winner.lease, 200, {"ok": True})
        self.assertEqual(
            self.store.begin("scope", "shared-key", "same-fp").status,
            200,
        )

    def test_validates_ttl_keys_status_lease_body_and_clock(self) -> None:
        invalid_ttls = (0, -1, float("nan"), float("inf"), True, "60")
        for ttl_seconds in invalid_ttls:
            with self.subTest(ttl_seconds=ttl_seconds):
                with self.assertRaises(IdempotencyValidationError):
                    IdempotencyStore(ttl_seconds=ttl_seconds)  # type: ignore[arg-type]
        with self.assertRaises(IdempotencyValidationError):
            IdempotencyStore(ttl=timedelta(0))
        with self.assertRaises(IdempotencyValidationError):
            IdempotencyStore(ttl_seconds=30, ttl=timedelta(seconds=30))
        with self.assertRaises(IdempotencyValidationError):
            IdempotencyStore(ttl="60")  # type: ignore[arg-type]
        with self.assertRaises(IdempotencyValidationError):
            IdempotencyStore(clock=123)  # type: ignore[arg-type]

        invalid_scopes = ("", "  ", 1, "s" * (MAX_SCOPE_LENGTH + 1))
        for scope in invalid_scopes:
            with self.subTest(scope=scope):
                with self.assertRaises(IdempotencyValidationError):
                    self.store.begin(scope, "key", "fp")  # type: ignore[arg-type]

        invalid_keys = ("", "  ", 1, "k" * (MAX_KEY_LENGTH + 1))
        for key in invalid_keys:
            with self.subTest(key=key):
                with self.assertRaises(IdempotencyValidationError):
                    self.store.begin("scope", key, "fp")  # type: ignore[arg-type]

        invalid_fingerprints = (
            "",
            "  ",
            1,
            "f" * (MAX_FINGERPRINT_LENGTH + 1),
        )
        for fingerprint in invalid_fingerprints:
            with self.subTest(fingerprint=fingerprint):
                with self.assertRaises(IdempotencyValidationError):
                    self.store.begin(
                        "scope",
                        "key",
                        fingerprint,  # type: ignore[arg-type]
                    )

        for lease in ("", "  ", 1, "l" * (MAX_LEASE_LENGTH + 1)):
            with self.subTest(lease=lease):
                with self.assertRaises(IdempotencyValidationError):
                    self.store.complete(
                        "scope",
                        "key",
                        lease,  # type: ignore[arg-type]
                        200,
                    )
                with self.assertRaises(IdempotencyValidationError):
                    self.store.release(
                        "scope",
                        "key",
                        lease,  # type: ignore[arg-type]
                    )

        begun = self.store.begin("scope", "status-key", "fp")
        assert begun.lease is not None
        for status in (99, 600, True, "200"):
            with self.subTest(status=status):
                with self.assertRaises(IdempotencyValidationError):
                    self.store.complete(
                        "scope",
                        "status-key",
                        begun.lease,
                        status,  # type: ignore[arg-type]
                        {},
                    )

        with self.assertRaises(IdempotencyValidationError):
            self.store.complete(
                "scope",
                "status-key",
                begun.lease,
                200,
                threading.Lock(),
            )

        with self.assertRaises(IdempotencyLeaseError) as caught:
            self.store.complete("scope", "missing", "lease", 200, {})
        self.assertEqual(caught.exception.reason, "record_not_found")

        naive_store = IdempotencyStore(clock=lambda: datetime(2026, 1, 1))
        with self.assertRaises(IdempotencyValidationError):
            naive_store.begin("scope", "key", "fp")
        non_datetime_store = IdempotencyStore(clock=lambda: 123)  # type: ignore[arg-type,return-value]
        with self.assertRaises(IdempotencyValidationError):
            non_datetime_store.begin("scope", "key", "fp")

        timedelta_store = IdempotencyStore(ttl=timedelta(seconds=30))
        self.assertEqual(timedelta_store.ttl_seconds, 30.0)


if __name__ == "__main__":
    unittest.main()
