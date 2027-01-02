"""End-to-end v0.4 scenario using only FlowForge public APIs."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from flowforge import (
    ApiKeyHasher,
    AuditOutcome,
    HealthCheckRegistry,
    IdempotencyState,
    IdempotencyStore,
    InMemoryApiKeyService,
    InMemoryAuditLog,
    InsufficientScopeError,
    MetricsRegistry,
    Principal,
    TokenBucketRateLimiter,
    __version__,
    compute_request_fingerprint,
)


class V04EndToEndTests(unittest.TestCase):
    def test_auth_rate_limit_idempotency_audit_and_metrics(self) -> None:
        self.assertEqual(__version__, "0.10.0")
        now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        monotonic_now = 0.0
        audit = InMemoryAuditLog()
        metrics = MetricsRegistry()

        requests = metrics.counter(
            "flowforge_http_requests_total",
            "HTTP requests handled by FlowForge",
            label_names=("principal", "method", "status"),
        )
        request_duration = metrics.histogram(
            "flowforge_http_request_duration_seconds",
            "HTTP request duration in seconds",
            label_names=("method",),
            buckets=(0.05, 0.1, 0.5, 1.0),
        )
        rate_limited = metrics.counter(
            "flowforge_rate_limit_denied_total",
            "Requests rejected by the rate limiter",
            label_names=("principal",),
        )
        idempotent_replays = metrics.counter(
            "flowforge_idempotent_replays_total",
            "Idempotent responses served from storage",
            label_names=("principal",),
        )

        auth = InMemoryApiKeyService(
            hasher=ApiKeyHasher(iterations=100_000),
            clock=lambda: now,
        )
        principal = Principal(
            principal_id="principal-alice",
            name="Alice",
            scopes=frozenset({"workflows:*", "runs:read"}),
        )
        auth.set_principal(principal)
        created = auth.create_api_key(
            principal,
            name="v0.4-e2e",
            scopes=("workflows:read",),
        )
        audit.append(
            "principal-alice",
            "api_key.create",
            "api_key",
            created.key_id,
            AuditOutcome.SUCCESS,
            request_id="req-auth",
            metadata={"scopes": sorted(created.metadata.scopes)},
        )

        authenticated = auth.verify_api_key(created.api_key)
        self.assertEqual(authenticated.principal_id, principal.principal_id)
        self.assertEqual(authenticated.scopes, frozenset({"workflows:read"}))
        authenticated.require_scope("workflows:read")
        with self.assertRaises(InsufficientScopeError):
            authenticated.require_scope("workflows:write")
        audit.append(
            principal.principal_id,
            "scope.authorize",
            "workflow",
            "wf-orders",
            AuditOutcome.DENIED,
            request_id="req-scope",
            metadata={"required_scope": "workflows:write"},
        )

        limiter = TokenBucketRateLimiter(
            capacity=2,
            refill_rate=1,
            clock=lambda: monotonic_now,
        )
        first = limiter.try_acquire(authenticated.principal_id)
        second = limiter.try_acquire(authenticated.principal_id)
        denied = limiter.try_acquire(authenticated.principal_id)
        other_principal = limiter.try_acquire("principal-bob")
        self.assertTrue(first.allowed)
        self.assertTrue(second.allowed)
        self.assertFalse(denied.allowed)
        self.assertGreater(denied.retry_after_seconds, 0)
        self.assertTrue(other_principal.allowed)
        rate_limited.inc(labels={"principal": authenticated.principal_id})
        requests.inc(
            labels={
                "principal": authenticated.principal_id,
                "method": "POST",
                "status": "429",
            }
        )
        request_duration.observe(0.08, labels={"method": "POST"})
        audit.append(
            authenticated.principal_id,
            "rate_limit.acquire",
            "rate_limit",
            authenticated.principal_id,
            AuditOutcome.DENIED,
            request_id="req-rate-limited",
            metadata={"remaining": denied.remaining},
        )

        idempotency = IdempotencyStore(clock=lambda: now)
        fingerprint = compute_request_fingerprint(
            "POST",
            "/api/v1/workflows",
            {"name": "orders"},
        )
        begun = idempotency.begin(
            authenticated.principal_id,
            "create-orders",
            fingerprint,
        )
        self.assertIs(begun.state, IdempotencyState.NEW)
        self.assertIsNotNone(begun.lease)
        assert begun.lease is not None
        completed = idempotency.complete(
            authenticated.principal_id,
            "create-orders",
            begun.lease,
            201,
            {"workflow_id": "wf-orders", "status": "created"},
        )
        self.assertIs(completed.state, IdempotencyState.COMPLETED)
        audit.append(
            authenticated.principal_id,
            "idempotency.complete",
            "idempotency_key",
            "create-orders",
            AuditOutcome.SUCCESS,
            request_id="req-create",
            metadata={"fingerprint": fingerprint, "status": completed.status},
        )

        replay = idempotency.begin(
            authenticated.principal_id,
            "create-orders",
            fingerprint,
        )
        self.assertIs(replay.state, IdempotencyState.COMPLETED)
        self.assertEqual(replay.status, 201)
        self.assertEqual(
            replay.body,
            {"workflow_id": "wf-orders", "status": "created"},
        )
        idempotent_replays.inc(labels={"principal": authenticated.principal_id})
        requests.inc(
            labels={
                "principal": authenticated.principal_id,
                "method": "POST",
                "status": "201",
            }
        )
        request_duration.observe(0.02, labels={"method": "POST"})
        audit.append(
            authenticated.principal_id,
            "idempotency.replay",
            "idempotency_key",
            "create-orders",
            AuditOutcome.SUCCESS,
            request_id="req-replay",
            metadata={"status": replay.status},
        )

        audit.verify_chain()
        events = audit.list()
        self.assertEqual(
            [event.action for event in events],
            [
                "api_key.create",
                "scope.authorize",
                "rate_limit.acquire",
                "idempotency.complete",
                "idempotency.replay",
            ],
        )
        self.assertEqual(
            [event.outcome for event in events],
            [
                AuditOutcome.SUCCESS,
                AuditOutcome.DENIED,
                AuditOutcome.DENIED,
                AuditOutcome.SUCCESS,
                AuditOutcome.SUCCESS,
            ],
        )
        self.assertEqual(events[-1].sequence, 5)
        self.assertEqual(events[-1].event_hash, audit.latest_hash())

        prometheus = metrics.render_prometheus()
        self.assertIn(
            "# HELP flowforge_http_requests_total HTTP requests handled by FlowForge",
            prometheus,
        )
        self.assertIn("# TYPE flowforge_http_requests_total counter", prometheus)
        self.assertIn(
            'flowforge_http_requests_total{principal="principal-alice",'
            'method="POST",status="201"} 1.0',
            prometheus,
        )
        self.assertIn(
            'flowforge_http_requests_total{principal="principal-alice",'
            'method="POST",status="429"} 1.0',
            prometheus,
        )
        self.assertIn(
            'flowforge_rate_limit_denied_total{principal="principal-alice"} 1.0',
            prometheus,
        )
        self.assertIn(
            'flowforge_idempotent_replays_total{principal="principal-alice"} 1.0',
            prometheus,
        )
        self.assertIn(
            "# TYPE flowforge_http_request_duration_seconds histogram",
            prometheus,
        )
        self.assertIn(
            'flowforge_http_request_duration_seconds_bucket{method="POST",le="0.1"} 2',
            prometheus,
        )
        self.assertIn(
            'flowforge_http_request_duration_seconds_bucket{method="POST",le="+Inf"} 2',
            prometheus,
        )
        self.assertIn(
            'flowforge_http_request_duration_seconds_count{method="POST"} 2',
            prometheus,
        )

        health = HealthCheckRegistry()
        health.register("auth_store", lambda: True)
        health.register(
            "audit_chain",
            lambda: {"status": "healthy", "events": len(events)},
        )
        self.assertEqual(health.run().overall, "healthy")


if __name__ == "__main__":
    unittest.main()
