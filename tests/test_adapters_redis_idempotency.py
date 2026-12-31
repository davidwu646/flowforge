"""Tests for distributed Redis idempotency claim/complete/fail transitions."""

from __future__ import annotations

import json
import unittest

from flowforge.adapters import (
    IDEMPOTENCY_CLAIM_SCRIPT,
    IDEMPOTENCY_COMPLETE_SCRIPT,
    IDEMPOTENCY_FAIL_SCRIPT,
    IdempotencyResult,
    IdempotencyState,
    RedisIdempotency,
    RedisIdempotencyError,
    RedisIdempotencyStore,
    RedisValidationError,
)
from tests.fake_redis import FakeRedis


class IdempotencySetup(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis(now=1000.0)
        self.store = RedisIdempotencyStore(
            self.redis,
            namespace="ff",
            ttl_seconds=60,
            clock=lambda: self.redis._now(),
        )

    def claim(self, key="order-1", fingerprint="fp-1", **kwargs):
        return self.store.claim("api", key, fingerprint, **kwargs)


class ClaimTests(IdempotencySetup):
    def test_first_claim_creates_in_progress_record(self):
        result = self.claim()
        self.assertEqual(result.state, IdempotencyState.NEW)
        self.assertIsNotNone(result.lease)
        self.assertEqual(result.retry_after_seconds, 60.0)
        self.assertIsNone(result.status)
        self.assertIsNone(result.body)
        self.assertEqual(self.redis.pttl("ff:idempotency:3.api.order-1"), 60000)

    def test_claim_uses_claim_script_and_record(self):
        result = self.claim()
        script, numkeys, args = self.redis.scripts[-1]
        self.assertEqual(script, IDEMPOTENCY_CLAIM_SCRIPT)
        self.assertEqual(numkeys, 1)
        self.assertEqual(args[0], "ff:idempotency:3.api.order-1")
        self.assertEqual(args[1], "fp-1")
        self.assertEqual(args[2], result.lease)
        record = json.loads(args[3])
        self.assertEqual(record["state"], "in_progress")
        self.assertEqual(record["fingerprint"], "fp-1")

    def test_second_claim_returns_in_progress_without_leaking_lease(self):
        first = self.claim()
        second = self.claim()
        self.assertEqual(second.state, IdempotencyState.IN_PROGRESS)
        self.assertIsNone(second.lease)
        self.assertEqual(second.retry_after_seconds, 60.0)
        self.assertNotEqual(first.lease, None)

    def test_claim_with_different_fingerprint_is_conflict(self):
        self.claim()
        result = self.claim(fingerprint="fp-other")
        self.assertEqual(result.state, IdempotencyState.CONFLICT)
        self.assertIsNone(result.lease)

    def test_conflict_does_not_overwrite_record(self):
        self.claim()
        self.claim(fingerprint="fp-other")
        stored = json.loads(self.redis.get("ff:idempotency:3.api.order-1"))
        self.assertEqual(stored["fingerprint"], "fp-1")

    def test_expired_in_progress_record_can_be_reclaimed(self):
        first = self.claim()
        self.redis.now += 60.1
        second = self.claim()
        self.assertEqual(second.state, IdempotencyState.NEW)
        self.assertIsNotNone(second.lease)
        self.assertNotEqual(first.lease, second.lease)

    def test_reclaimed_record_can_use_new_fingerprint_after_expiration(self):
        self.claim()
        self.redis.now += 60.1
        result = self.claim(fingerprint="new-fp")
        self.assertEqual(result.state, IdempotencyState.NEW)

    def test_claim_ttl_override(self):
        result = self.claim(ttl_seconds=5)
        self.assertEqual(result.retry_after_seconds, 5.0)
        self.assertEqual(self.redis.pttl("ff:idempotency:3.api.order-1"), 5000)

    def test_claim_scopes_are_isolated(self):
        self.claim(key="same", fingerprint="fp-a")
        other = self.store.claim("other", "same", "fp-b")
        self.assertEqual(other.state, IdempotencyState.NEW)
        self.assertIsNotNone(other.lease)

    def test_claim_key_uses_scope_and_dot(self):
        self.claim(key="k")
        self.assertIn("ff:idempotency:3.api.k", self.redis.values)

    def test_claim_validation(self):
        with self.assertRaises(RedisValidationError):
            self.store.claim("bad:scope", "key", "fp")
        with self.assertRaises(RedisValidationError):
            self.store.claim("api", "bad:key", "fp")
        with self.assertRaises(RedisValidationError):
            self.store.claim("api", "key", "")
        with self.assertRaises(RedisValidationError):
            self.store.claim("api", "key", "x" * 513)
        with self.assertRaises(RedisValidationError):
            self.claim(ttl_seconds=0)

    def test_begin_alias_matches_claim(self):
        result = self.store.begin("api", "alias-key", "fp")
        self.assertEqual(result.state, IdempotencyState.NEW)
        self.assertIsNotNone(result.lease)


class CompleteTests(IdempotencySetup):
    def test_complete_stores_status_and_body(self):
        lease = self.claim().lease
        assert lease is not None
        result = self.store.complete("api", "order-1", lease, 201, {"id": "o-1"})
        self.assertEqual(result.state, IdempotencyState.COMPLETED)
        self.assertEqual(result.status, 201)
        self.assertEqual(result.body, {"id": "o-1"})
        self.assertEqual(result.response_status, 201)
        self.assertEqual(result.response_body, {"id": "o-1"})
        self.assertIsNone(result.lease)

    def test_complete_uses_lua_script(self):
        lease = self.claim().lease
        assert lease is not None
        self.store.complete("api", "order-1", lease, 204)
        script, numkeys, args = self.redis.scripts[-1]
        self.assertEqual(script, IDEMPOTENCY_COMPLETE_SCRIPT)
        self.assertEqual(numkeys, 1)
        self.assertEqual(args[0], "ff:idempotency:3.api.order-1")
        self.assertEqual(args[1], lease)
        self.assertEqual(args[2], "null")
        self.assertEqual(int(args[5]), 204)

    def test_completed_claim_replays_response(self):
        lease = self.claim().lease
        assert lease is not None
        self.store.complete("api", "order-1", lease, 200, {"ok": True})
        replay = self.claim()
        self.assertEqual(replay.state, IdempotencyState.COMPLETED)
        self.assertEqual(replay.status, 200)
        self.assertEqual(replay.body, {"ok": True})
        self.assertIsNone(replay.lease)

    def test_completed_claim_with_different_fingerprint_conflicts(self):
        lease = self.claim().lease
        assert lease is not None
        self.store.complete("api", "order-1", lease, 200, {"ok": True})
        conflict = self.claim(fingerprint="other")
        self.assertEqual(conflict.state, IdempotencyState.CONFLICT)
        self.assertEqual(conflict.status, 200)
        self.assertEqual(conflict.body, {"ok": True})

    def test_complete_with_wrong_lease_fails(self):
        self.claim()
        with self.assertRaises(RedisIdempotencyError) as caught:
            self.store.complete("api", "order-1", "wrong", 200)
        self.assertEqual(caught.exception.details["state"], "lease_mismatch")

    def test_complete_missing_record_fails(self):
        with self.assertRaises(RedisIdempotencyError) as caught:
            self.store.complete("api", "missing", "lease", 200)
        self.assertEqual(caught.exception.details["state"], "not_found")

    def test_complete_already_completed_preserves_first_result(self):
        lease = self.claim().lease
        assert lease is not None
        self.store.complete("api", "order-1", lease, 200, {"first": True})
        result = self.store.complete("api", "order-1", "anything", 500, {"second": True})
        self.assertEqual(result.state, IdempotencyState.COMPLETED)
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body, {"first": True})

    def test_complete_ttl_is_applied(self):
        lease = self.claim().lease
        assert lease is not None
        self.redis.now += 30
        self.store.complete("api", "order-1", lease, 200, {"ok": True}, ttl_seconds=10)
        self.assertEqual(self.redis.pttl("ff:idempotency:3.api.order-1"), 10000)
        self.redis.now += 10.1
        self.assertIsNone(self.store.get("api", "order-1"))

    def test_complete_output_is_isolated_from_mutation(self):
        lease = self.claim().lease
        assert lease is not None
        body = {"nested": {"x": 1}}
        self.store.complete("api", "order-1", lease, 200, body)
        stored = self.store.get("api", "order-1")
        assert stored is not None
        self.assertEqual(stored.body, {"nested": {"x": 1}})
        body["nested"]["x"] = 2
        stored_again = self.store.get("api", "order-1")
        assert stored_again is not None
        self.assertEqual(stored_again.body["nested"]["x"], 1)

    def test_complete_validation(self):
        lease = self.claim().lease
        assert lease is not None
        for status in (0, 99, 600, True, "200"):
            with self.subTest(status=status), self.assertRaises(RedisValidationError):
                self.store.complete("api", "order-1", lease, status)  # type: ignore[arg-type]
        with self.assertRaises(RedisValidationError):
            self.store.complete("api", "order-1", "", 200)
        with self.assertRaises(RedisIdempotencyError):
            self.store.complete("api", "order-1", lease, 200, {"bad": object()})

    def test_complete_numeric_and_string_bodies(self):
        lease = self.claim().lease
        assert lease is not None
        result = self.store.complete("api", "order-1", lease, 200, [1, "two"])
        self.assertEqual(result.body, [1, "two"])


class FailAndLookupTests(IdempotencySetup):
    def test_fail_deletes_in_progress_record(self):
        lease = self.claim().lease
        assert lease is not None
        result = self.store.fail("api", "order-1", lease)
        self.assertEqual(result.state, IdempotencyState.FAILED)
        self.assertIsNone(self.store.get("api", "order-1"))

    def test_fail_uses_fail_script(self):
        lease = self.claim().lease
        assert lease is not None
        self.store.fail("api", "order-1", lease)
        script, numkeys, args = self.redis.scripts[-1]
        self.assertEqual(script, IDEMPOTENCY_FAIL_SCRIPT)
        self.assertEqual(numkeys, 1)
        self.assertEqual(args[:2], ("ff:idempotency:3.api.order-1", lease))

    def test_fail_allows_new_claim_with_different_fingerprint(self):
        lease = self.claim().lease
        assert lease is not None
        self.store.fail("api", "order-1", lease)
        result = self.claim(fingerprint="new-fp")
        self.assertEqual(result.state, IdempotencyState.NEW)

    def test_fail_with_wrong_lease_fails(self):
        self.claim()
        with self.assertRaises(RedisIdempotencyError) as caught:
            self.store.fail("api", "order-1", "wrong")
        self.assertEqual(caught.exception.details["state"], "lease_mismatch")

    def test_fail_missing_record_is_idempotent(self):
        self.assertEqual(
            self.store.fail("api", "missing", "lease").state,
            IdempotencyState.FAILED,
        )

    def test_fail_keeps_completed_record(self):
        lease = self.claim().lease
        assert lease is not None
        self.store.complete("api", "order-1", lease, 200, {"ok": True})
        result = self.store.fail("api", "order-1", lease)
        self.assertEqual(result.state, IdempotencyState.COMPLETED)
        self.assertEqual(result.body, {"ok": True})

    def test_release_alias_points_to_fail(self):
        self.assertIs(RedisIdempotencyStore.release, RedisIdempotencyStore.fail)
        self.assertIs(RedisIdempotency, RedisIdempotencyStore)

    def test_get_returns_none_for_missing(self):
        self.assertIsNone(self.store.get("api", "missing"))

    def test_get_returns_current_state(self):
        lease = self.claim().lease
        assert lease is not None
        self.assertEqual(self.store.get("api", "order-1").state, IdempotencyState.IN_PROGRESS)
        self.store.complete("api", "order-1", lease, 201, {"x": 1})
        record = self.store.get("api", "order-1")
        assert record is not None
        self.assertEqual(record.state, IdempotencyState.COMPLETED)
        self.assertEqual(record.status, 201)
        self.assertEqual(record.body, {"x": 1})

    def test_delete_removes_record(self):
        self.claim()
        self.assertEqual(self.store.delete("api", "order-1"), 1)
        self.assertEqual(self.store.delete("api", "order-1"), 0)

    def test_fail_validation(self):
        with self.assertRaises(RedisValidationError):
            self.store.fail("api", "order-1", "")

    def test_constructor_validation(self):
        with self.assertRaises(RedisValidationError):
            RedisIdempotencyStore(None)  # type: ignore[arg-type]
        with self.assertRaises(RedisValidationError):
            RedisIdempotencyStore(FakeRedis(), ttl_seconds=0)
        with self.assertRaises(RedisValidationError):
            RedisIdempotencyStore(FakeRedis(), namespace="bad namespace")
        with self.assertRaises(RedisValidationError):
            RedisIdempotencyStore(FakeRedis(), clock="bad")  # type: ignore[arg-type]

    def test_corrupt_record_raises_structured_error(self):
        self.redis.set("ff:idempotency:3.api.order-1", "{bad")
        with self.assertRaises(RedisIdempotencyError):
            self.store.get("api", "order-1")

    def test_custom_domain(self):
        store = RedisIdempotencyStore(self.redis, namespace="ff", domain="idem")
        lease = store.claim("api", "order-1", "fp").lease
        assert lease is not None
        self.assertIn("ff:idem:3.api.order-1", self.redis.values)

    def test_result_alias_properties(self):
        lease = self.claim().lease
        assert lease is not None
        result = self.store.complete("api", "order-1", lease, 202, {"queued": True})
        self.assertIsInstance(result, IdempotencyResult)
        self.assertEqual(result.response_status, result.status)
        self.assertEqual(result.response_body, result.body)


if __name__ == "__main__":
    unittest.main()
