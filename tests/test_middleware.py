"""Standard-library tests for the FlowForge WSGI security middleware."""

from __future__ import annotations

import io
import json
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge import (
    ApiKeyHasher,
    AuditOutcome,
    FlowForgeMiddleware,
    IdempotencyStore,
    InMemoryApiKeyService,
    InMemoryAuditLog,
    MiddlewareConfig,
    MiddlewareConfigurationError,
    Principal,
    ScopeRule,
    TokenBucketRateLimiter,
    compute_request_fingerprint,
    create_middleware,
    resolve_required_scope,
)

T0 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)


class FloatClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class DateTimeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class FakeWSGIApp:
    def __init__(
        self,
        *,
        statuses: tuple[int, ...] = (200,),
        headers: tuple[tuple[str, str], ...] = (("X-Fake", "yes"),),
        use_write: bool = False,
        fail_on_calls: set[int] | None = None,
    ) -> None:
        self.statuses = statuses
        self.headers = headers
        self.use_write = use_write
        self.fail_on_calls = set() if fail_on_calls is None else set(fail_on_calls)
        self.calls = 0
        self.seen_environ: list[dict[str, Any]] = []
        self.seen_bodies: list[bytes] = []

    def __call__(
        self,
        environ: dict[str, Any],
        start_response: Any,
    ) -> list[bytes]:
        self.calls += 1
        call = self.calls
        self.seen_environ.append(environ)
        stream = environ.get("wsgi.input")
        body = stream.read() if stream is not None else b""
        self.seen_bodies.append(body)
        if call in self.fail_on_calls:
            raise RuntimeError("downstream failed with api-key-like-secret")

        status = self.statuses[min(call - 1, len(self.statuses) - 1)]
        principal = environ.get("flowforge.principal")
        payload = {
            "ok": status < 400,
            "call": call,
            "method": environ.get("REQUEST_METHOD"),
            "path": environ.get("PATH_INFO"),
            "request_id": environ.get("flowforge.request_id"),
            "principal": getattr(principal, "principal_id", None),
            "required_scope": environ.get("flowforge.required_scope"),
            "body": body.decode("utf-8") if body else "",
        }
        payload_bytes = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        response_headers = [
            ("Content-Type", "application/json; charset=utf-8"),
            *self.headers,
        ]
        if self.use_write:
            write = start_response(f"{status} Fake", response_headers)
            write(payload_bytes)
            return []
        start_response(f"{status} Fake", response_headers)
        return [payload_bytes]


@dataclass
class Stack:
    app: FakeWSGIApp
    middleware: FlowForgeMiddleware
    auth: InMemoryApiKeyService
    key: str
    principal: Principal
    limiter: TokenBucketRateLimiter
    idempotency: IdempotencyStore
    audit: InMemoryAuditLog
    float_clock: FloatClock
    datetime_clock: DateTimeClock


def build_stack(
    *,
    config: MiddlewareConfig | None = None,
    capacity: float = 100.0,
    refill_rate: float = 1.0,
    principal_scopes: tuple[str, ...] = ("workflows:*", "runs:read"),
    key_scopes: tuple[str, ...] | None = None,
    app: FakeWSGIApp | None = None,
    idempotency_ttl: float = 300.0,
) -> Stack:
    float_clock = FloatClock()
    datetime_clock = DateTimeClock()
    auth = InMemoryApiKeyService(
        hasher=ApiKeyHasher(iterations=100_000),
        clock=datetime_clock,
    )
    principal = Principal(
        principal_id="alice",
        name="Alice",
        scopes=frozenset(principal_scopes),
    )
    auth.set_principal(principal)
    created = auth.create_api_key(
        principal,
        name="middleware-test",
        scopes=key_scopes,
    )
    limiter = TokenBucketRateLimiter(
        capacity=capacity,
        refill_rate=refill_rate,
        clock=float_clock,
    )
    idempotency = IdempotencyStore(
        ttl_seconds=idempotency_ttl,
        clock=datetime_clock,
    )
    audit = InMemoryAuditLog()
    resolved_app = FakeWSGIApp() if app is None else app
    resolved_config = MiddlewareConfig() if config is None else config
    middleware = FlowForgeMiddleware(
        resolved_app,
        auth=auth,
        rate_limiter=limiter,
        idempotency_store=idempotency,
        audit_log=audit,
        config=resolved_config,
    )
    return Stack(
        app=resolved_app,
        middleware=middleware,
        auth=auth,
        key=created.api_key,
        principal=principal,
        limiter=limiter,
        idempotency=idempotency,
        audit=audit,
        float_clock=float_clock,
        datetime_clock=datetime_clock,
    )


def invoke(
    application: Any,
    method: str,
    path: str,
    *,
    body: Any | None = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
    query_string: str = "",
    content_length: str | None = None,
    remote_addr: str = "127.0.0.1",
) -> tuple[int, dict[str, str], bytes]:
    if raw_body is not None:
        request_body = raw_body
    elif body is not None:
        request_body = json.dumps(
            body,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    else:
        request_body = b""

    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query_string,
        "REMOTE_ADDR": remote_addr,
        "wsgi.input": io.BytesIO(request_body),
        "wsgi.url_scheme": "http",
        "SERVER_NAME": "testserver",
        "SERVER_PORT": "80",
        "CONTENT_LENGTH": (
            str(len(request_body)) if content_length is None else content_length
        ),
    }
    for name, value in (headers or {}).items():
        normalized = name.upper().replace("-", "_")
        if normalized == "CONTENT_TYPE":
            environ["CONTENT_TYPE"] = value
        elif normalized == "CONTENT_LENGTH":
            environ["CONTENT_LENGTH"] = value
        else:
            environ[f"HTTP_{normalized}"] = value

    captured: dict[str, Any] = {}

    def start_response(
        status: str,
        response_headers: list[tuple[str, str]],
        exc_info: Any = None,
    ) -> Any:
        captured["status"] = status
        captured["headers"] = dict(response_headers)
        return lambda data: None

    chunks = application(environ, start_response)
    response_body = b"".join(chunks)
    status_code = int(captured["status"].split(" ", 1)[0])
    normalized_headers = {
        name.lower(): value for name, value in captured["headers"].items()
    }
    return status_code, normalized_headers, response_body


def response_json(body: bytes) -> dict[str, Any]:
    return json.loads(body.decode("utf-8"))


class MiddlewareAuthenticationTests(unittest.TestCase):
    def test_bearer_token_authenticates_sets_request_id_and_audits_success(
        self,
    ) -> None:
        stack = build_stack()

        status, headers, body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers={"Authorization": f"Bearer {stack.key}"},
        )

        self.assertEqual(status, 200)
        payload = response_json(body)
        self.assertEqual(payload["principal"], "alice")
        self.assertEqual(payload["request_id"], headers["x-request-id"])
        self.assertEqual(headers["x-fake"], "yes")
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(stack.app.calls, 1)

        events = stack.audit.list()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.actor_id, "alice")
        self.assertEqual(event.action, "http.request")
        self.assertEqual(event.outcome, AuditOutcome.SUCCESS)
        self.assertEqual(event.request_id, headers["x-request-id"])
        self.assertEqual(event.metadata["status_code"], 200)
        self.assertEqual(event.metadata["method"], "GET")
        self.assertEqual(event.metadata["path"], "/api/v1/workflows")
        self.assertEqual(event.metadata["required_scope"], "workflows:read")
        self.assertTrue(event.metadata["authenticated"])
        stack.audit.verify_chain()

    def test_x_api_key_header_authenticates(self) -> None:
        stack = build_stack()

        status, headers, body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/runs",
            headers={"X-API-Key": stack.key},
        )

        self.assertEqual(status, 200)
        self.assertEqual(response_json(body)["principal"], "alice")
        self.assertEqual(
            stack.audit.list()[0].metadata["required_scope"],
            "runs:read",
        )
        self.assertTrue(headers["x-request-id"])

    def test_valid_header_wins_when_other_credential_is_invalid(self) -> None:
        stack = build_stack()

        status, _headers, body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers={
                "Authorization": "Bearer definitely-not-a-valid-key",
                "X-API-Key": stack.key,
            },
        )

        self.assertEqual(status, 200)
        self.assertEqual(response_json(body)["principal"], "alice")

    def test_missing_invalid_and_unknown_credentials_share_generic_401(self) -> None:
        stack = build_stack()
        invalid_key = "ff-" + ("x" * 64)
        cases = [
            {},
            {"Authorization": "Basic dXNlcjpwYXNz"},
            {"Authorization": "Bearer malformed"},
            {"X-API-Key": invalid_key},
        ]
        responses: list[tuple[int, bytes]] = []

        for headers in cases:
            status, response_headers, body = invoke(
                stack.middleware,
                "GET",
                "/api/v1/workflows",
                headers=headers,
            )
            responses.append((status, body))
            self.assertEqual(response_headers["www-authenticate"], "Bearer")

        self.assertEqual(stack.app.calls, 0)
        self.assertTrue(all(status == 401 for status, _body in responses))
        self.assertEqual(len({body for _status, body in responses}), 1)
        error = response_json(responses[0][1])["error"]
        self.assertEqual(error["code"], "UNAUTHORIZED")
        self.assertEqual(error["details"], {})
        self.assertNotIn(invalid_key, responses[-1][1].decode("utf-8"))

        events = stack.audit.list()
        self.assertEqual(len(events), len(cases))
        for event in events:
            self.assertEqual(event.actor_id, "anonymous")
            self.assertEqual(event.outcome, AuditOutcome.DENIED)
            self.assertEqual(event.metadata["reason"], "unauthenticated")
            self.assertNotIn(stack.key, json.dumps(event.to_dict()))

    def test_revoked_expired_and_disabled_keys_are_indistinguishable_401(
        self,
    ) -> None:
        clock = DateTimeClock()
        auth = InMemoryApiKeyService(
            hasher=ApiKeyHasher(iterations=100_000),
            clock=clock,
        )
        app = FakeWSGIApp()
        audit = InMemoryAuditLog()
        config = MiddlewareConfig(
            rate_limit_enabled=False,
            idempotency_enabled=False,
        )
        middleware = FlowForgeMiddleware(
            app,
            auth=auth,
            audit_log=audit,
            config=config,
        )

        revoked_principal = Principal(
            principal_id="revoked-user",
            name="Revoked",
            scopes={"workflows:read"},
        )
        auth.set_principal(revoked_principal)
        revoked_key = auth.create_api_key(revoked_principal, name="revoked")
        auth.revoke_api_key(revoked_key.key_id)

        expired_principal = Principal(
            principal_id="expired-user",
            name="Expired",
            scopes={"workflows:read"},
        )
        auth.set_principal(expired_principal)
        expired_key = auth.create_api_key(
            expired_principal,
            name="expired",
            expires_at=T0 + timedelta(seconds=5),
        )
        clock.advance(10)

        disabled_principal = Principal(
            principal_id="disabled-user",
            name="Disabled",
            scopes={"workflows:read"},
        )
        auth.set_principal(disabled_principal)
        disabled_key = auth.create_api_key(disabled_principal, name="disabled")
        auth.disable_principal(disabled_principal.principal_id)

        bodies: list[bytes] = []
        for key in (revoked_key.api_key, expired_key.api_key, disabled_key.api_key):
            status, _headers, body = invoke(
                middleware,
                "GET",
                "/api/v1/workflows",
                headers={"X-API-Key": key},
            )
            self.assertEqual(status, 401)
            self.assertNotIn(key, body.decode("utf-8"))
            bodies.append(body)

        self.assertEqual(len(set(bodies)), 1)
        self.assertEqual(app.calls, 0)
        self.assertTrue(
            all(event.outcome is AuditOutcome.DENIED for event in audit.list())
        )

    def test_scope_mapping_enforces_method_scopes_and_wildcards(self) -> None:
        stack = build_stack()

        get_status, _headers, _body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers={"X-API-Key": stack.key},
        )
        post_status, _headers, _body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body={"name": "orders"},
            headers={"X-API-Key": stack.key},
        )

        self.assertEqual(get_status, 200)
        self.assertEqual(post_status, 200)
        self.assertEqual(stack.app.calls, 2)
        self.assertEqual(
            stack.app.seen_environ[0]["flowforge.required_scope"],
            "workflows:read",
        )
        self.assertEqual(
            stack.app.seen_environ[1]["flowforge.required_scope"],
            "workflows:write",
        )

    def test_insufficient_scope_returns_403_and_audits_denied(self) -> None:
        stack = build_stack(key_scopes=("workflows:read",))

        status, _headers, body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body={"name": "orders"},
            headers={"X-API-Key": stack.key},
        )

        self.assertEqual(status, 403)
        error = response_json(body)["error"]
        self.assertEqual(error["code"], "INSUFFICIENT_SCOPE")
        self.assertEqual(error["details"], {"required_scope": "workflows:write"})
        self.assertNotIn(stack.key, body.decode("utf-8"))
        self.assertEqual(stack.app.calls, 0)
        event = stack.audit.list()[0]
        self.assertEqual(event.actor_id, "alice")
        self.assertEqual(event.outcome, AuditOutcome.DENIED)
        self.assertEqual(event.metadata["required_scope"], "workflows:write")

    def test_unmapped_route_fails_closed_with_403(self) -> None:
        stack = build_stack()

        status, _headers, body = invoke(
            stack.middleware,
            "GET",
            "/admin/export",
            headers={"X-API-Key": stack.key},
        )

        self.assertEqual(status, 403)
        error = response_json(body)["error"]
        self.assertEqual(error["code"], "ROUTE_NOT_ALLOWED")
        self.assertEqual(stack.app.calls, 0)
        self.assertEqual(stack.audit.list()[0].outcome, AuditOutcome.DENIED)

    def test_custom_scope_rules_and_default_scope(self) -> None:
        config = MiddlewareConfig(
            scope_rules=(
                ScopeRule("POST", "/custom/items/{item_id}", "custom:write"),
            ),
            default_scope="fallback:read",
        )
        stack = build_stack(
            config=config,
            principal_scopes=("custom:write", "fallback:read"),
        )

        custom_status, _headers, _body = invoke(
            stack.middleware,
            "POST",
            "/custom/items/42",
            body={},
            headers={"X-API-Key": stack.key},
        )
        fallback_status, _headers, _body = invoke(
            stack.middleware,
            "GET",
            "/anything/else",
            headers={"X-API-Key": stack.key},
        )

        self.assertEqual(custom_status, 200)
        self.assertEqual(fallback_status, 200)
        self.assertEqual(
            stack.app.seen_environ[0]["flowforge.required_scope"],
            "custom:write",
        )
        self.assertEqual(
            stack.app.seen_environ[1]["flowforge.required_scope"],
            "fallback:read",
        )
        self.assertEqual(
            resolve_required_scope("POST", "/api/v1/workflows/wf-1/trigger"),
            "workflows:write",
        )

    def test_health_path_is_auth_exempt_but_still_audited(self) -> None:
        stack = build_stack()

        for path, headers in (
            ("/health", {}),
            ("/health/", {}),
            ("/health", {"Authorization": "Bearer invalid"}),
        ):
            status, _response_headers, body = invoke(
                stack.middleware,
                "GET",
                path,
                headers=headers,
            )
            self.assertEqual(status, 200)
            self.assertIsNone(response_json(body)["principal"])

        self.assertEqual(stack.app.calls, 3)
        events = stack.audit.list()
        self.assertEqual(len(events), 3)
        self.assertTrue(
            all(
                event.actor_id == "anonymous"
                and event.outcome is AuditOutcome.SUCCESS
                and event.metadata["authenticated"] is False
                and "required_scope" not in event.metadata
                for event in events
            )
        )

    def test_auth_switch_disables_authentication_and_scope_checks(self) -> None:
        stack = build_stack(
            config=MiddlewareConfig(auth_enabled=False),
        )

        status, _headers, body = invoke(
            stack.middleware,
            "GET",
            "/unmapped",
        )

        self.assertEqual(status, 200)
        self.assertIsNone(response_json(body)["principal"])
        self.assertEqual(stack.app.calls, 1)
        self.assertFalse(stack.audit.list()[0].metadata["authenticated"])


class MiddlewareRateLimitTests(unittest.TestCase):
    def test_rate_limit_returns_429_retry_after_and_audits_denied(self) -> None:
        stack = build_stack(capacity=1, refill_rate=0.5)

        first_status, _headers, _body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers={"X-API-Key": stack.key},
        )
        second_status, second_headers, second_body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers={"X-API-Key": stack.key},
        )

        self.assertEqual(first_status, 200)
        self.assertEqual(second_status, 429)
        self.assertEqual(second_headers["retry-after"], "2")
        error = response_json(second_body)["error"]
        self.assertEqual(error["code"], "RATE_LIMITED")
        self.assertEqual(error["details"], {"retry_after_seconds": 2})
        self.assertEqual(stack.app.calls, 1)

        events = stack.audit.list()
        self.assertEqual(events[0].outcome, AuditOutcome.SUCCESS)
        self.assertEqual(events[1].outcome, AuditOutcome.DENIED)
        self.assertEqual(events[1].metadata["retry_after_seconds"], 2)

    def test_rate_limit_buckets_are_isolated_by_principal(self) -> None:
        stack = build_stack(capacity=1)
        bob = Principal(
            principal_id="bob",
            name="Bob",
            scopes={"workflows:read"},
        )
        stack.auth.set_principal(bob)
        bob_key = stack.auth.create_api_key(bob, name="bob-key").api_key

        alice_first, _headers, _body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers={"X-API-Key": stack.key},
        )
        bob_first, _headers, _body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers={"X-API-Key": bob_key},
        )
        alice_second, _headers, _body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers={"X-API-Key": stack.key},
        )
        bob_second, _headers, _body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers={"X-API-Key": bob_key},
        )

        self.assertEqual(
            [alice_first, bob_first, alice_second, bob_second],
            [200, 200, 429, 429],
        )
        self.assertEqual(stack.app.calls, 2)

    def test_rate_limit_switch_bypasses_limiter(self) -> None:
        stack = build_stack(
            capacity=1,
            config=MiddlewareConfig(rate_limit_enabled=False),
        )

        statuses = [
            invoke(
                stack.middleware,
                "GET",
                "/api/v1/workflows",
                headers={"X-API-Key": stack.key},
            )[0]
            for _ in range(2)
        ]

        self.assertEqual(statuses, [200, 200])
        self.assertEqual(stack.app.calls, 2)
        self.assertEqual(len(stack.limiter), 0)


class MiddlewareIdempotencyTests(unittest.TestCase):
    def test_idempotent_post_replays_cached_response_without_second_call(self) -> None:
        stack = build_stack(app=FakeWSGIApp(statuses=(201,)))
        headers = {
            "X-API-Key": stack.key,
            "Idempotency-Key": "order-123",
        }
        body = {"name": "orders"}

        first_status, first_headers, first_body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body=body,
            headers=headers,
        )
        second_status, second_headers, second_body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body=body,
            headers=headers,
        )

        self.assertEqual(first_status, 201)
        self.assertEqual(second_status, 201)
        self.assertEqual(first_body, second_body)
        self.assertEqual(response_json(second_body)["call"], 1)
        self.assertNotEqual(first_headers["x-request-id"], second_headers["x-request-id"])
        self.assertEqual(second_headers["idempotency-replayed"], "true")
        self.assertEqual(second_headers["x-fake"], "yes")
        self.assertEqual(stack.app.calls, 1)
        self.assertEqual(len(stack.idempotency), 1)

        events = stack.audit.list()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].outcome, AuditOutcome.SUCCESS)
        self.assertEqual(events[1].outcome, AuditOutcome.SUCCESS)
        self.assertNotIn("idempotent_replay", events[0].metadata)
        self.assertTrue(events[1].metadata["idempotent_replay"])
        self.assertEqual(events[1].request_id, second_headers["x-request-id"])

    def test_idempotency_reused_key_with_different_body_conflicts_409(self) -> None:
        stack = build_stack(
            app=FakeWSGIApp(statuses=(201,)),
            config=MiddlewareConfig(idempotency_enabled=True),
        )
        idempotency_key = "customer-secret-idempotency-key"
        headers = {
            "X-API-Key": stack.key,
            "Idempotency-Key": idempotency_key,
        }

        first_status, _headers, _body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body={"name": "first"},
            headers=headers,
        )
        second_status, _headers, second_body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body={"name": "second"},
            headers=headers,
        )

        self.assertEqual(first_status, 201)
        self.assertEqual(second_status, 409)
        error = response_json(second_body)["error"]
        self.assertEqual(error["code"], "IDEMPOTENCY_CONFLICT")
        self.assertNotIn(idempotency_key, second_body.decode("utf-8"))
        self.assertEqual(stack.app.calls, 1)
        self.assertEqual(stack.audit.list()[1].outcome, AuditOutcome.DENIED)

    def test_idempotency_in_progress_returns_409_and_retry_after(self) -> None:
        stack = build_stack(idempotency_ttl=30.0)
        fingerprint = compute_request_fingerprint(
            "POST",
            "/api/v1/workflows",
            {"name": "orders"},
        )
        begun = stack.idempotency.begin(
            stack.principal.principal_id,
            "busy-key",
            fingerprint,
        )

        status, headers, body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body={"name": "orders"},
            headers={
                "X-API-Key": stack.key,
                "Idempotency-Key": "busy-key",
            },
        )

        self.assertEqual(begun.state.value, "new")
        self.assertEqual(status, 409)
        self.assertEqual(headers["retry-after"], "30")
        error = response_json(body)["error"]
        self.assertEqual(error["code"], "IDEMPOTENCY_IN_PROGRESS")
        self.assertEqual(error["details"], {"retry_after_seconds": 30})
        self.assertEqual(stack.app.calls, 0)
        self.assertEqual(stack.audit.list()[0].outcome, AuditOutcome.DENIED)

    def test_idempotent_5xx_response_releases_lease_for_retry(self) -> None:
        app = FakeWSGIApp(statuses=(503, 201))
        stack = build_stack(app=app)
        headers = {
            "X-API-Key": stack.key,
            "Idempotency-Key": "retry-order",
        }
        body = {"name": "orders"}

        first_status, _headers, _body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body=body,
            headers=headers,
        )
        second_status, _headers, _body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body=body,
            headers=headers,
        )
        third_status, third_headers, _body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body=body,
            headers=headers,
        )

        self.assertEqual(first_status, 503)
        self.assertEqual(second_status, 201)
        self.assertEqual(third_status, 201)
        self.assertEqual(third_headers["idempotency-replayed"], "true")
        self.assertEqual(stack.app.calls, 2)
        self.assertEqual(len(stack.idempotency), 1)
        self.assertEqual(
            [event.outcome for event in stack.audit.list()],
            [AuditOutcome.FAILURE, AuditOutcome.SUCCESS, AuditOutcome.SUCCESS],
        )

    def test_downstream_exception_returns_generic_500_and_releases_lease(self) -> None:
        app = FakeWSGIApp(statuses=(201,), fail_on_calls={1})
        stack = build_stack(app=app)
        headers = {
            "X-API-Key": stack.key,
            "Idempotency-Key": "exception-order",
        }
        body = {"name": "orders"}

        with self.assertLogs("flowforge.app.middleware", level="ERROR"):
            first_status, _headers, first_body = invoke(
                stack.middleware,
                "POST",
                "/api/v1/workflows",
                body=body,
                headers=headers,
            )

        self.assertEqual(first_status, 500)
        error = response_json(first_body)["error"]
        self.assertEqual(error["code"], "INTERNAL_ERROR")
        self.assertNotIn("downstream failed", first_body.decode("utf-8"))
        self.assertNotIn(stack.key, first_body.decode("utf-8"))
        self.assertEqual(len(stack.idempotency), 0)
        self.assertEqual(stack.audit.list()[0].outcome, AuditOutcome.FAILURE)

        second_status, _headers, _body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body=body,
            headers=headers,
        )
        self.assertEqual(second_status, 201)
        self.assertEqual(stack.app.calls, 2)

    def test_idempotency_switch_disables_replay_and_body_buffering(self) -> None:
        stack = build_stack(
            config=MiddlewareConfig(idempotency_enabled=False),
        )
        headers = {
            "X-API-Key": stack.key,
            "Idempotency-Key": "same-key",
        }
        body = {"name": "orders"}

        responses = [
            invoke(
                stack.middleware,
                "POST",
                "/api/v1/workflows",
                body=body,
                headers=headers,
            )
            for _ in range(2)
        ]

        self.assertEqual([response[0] for response in responses], [200, 200])
        self.assertNotIn("idempotency-replayed", responses[1][1])
        self.assertEqual(stack.app.calls, 2)
        self.assertEqual(len(stack.idempotency), 0)
        self.assertEqual(stack.app.seen_bodies, [b'{"name":"orders"}'] * 2)

    def test_idempotency_key_is_ignored_for_get_requests(self) -> None:
        stack = build_stack()
        headers = {
            "X-API-Key": stack.key,
            "Idempotency-Key": "ignored-on-get",
        }

        first_status, first_headers, _body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers=headers,
        )
        second_status, second_headers, _body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers=headers,
        )

        self.assertEqual([first_status, second_status], [200, 200])
        self.assertNotIn("idempotency-replayed", first_headers)
        self.assertNotIn("idempotency-replayed", second_headers)
        self.assertEqual(stack.app.calls, 2)
        self.assertEqual(len(stack.idempotency), 0)

    def test_invalid_idempotency_key_is_rejected_without_echo(self) -> None:
        stack = build_stack()
        invalid_key = "k" * 300

        status, _headers, body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body={},
            headers={
                "X-API-Key": stack.key,
                "Idempotency-Key": invalid_key,
            },
        )

        self.assertEqual(status, 400)
        error = response_json(body)["error"]
        self.assertEqual(error["code"], "INVALID_IDEMPOTENCY_KEY")
        self.assertNotIn(invalid_key, body.decode("utf-8"))
        self.assertEqual(stack.app.calls, 0)
        self.assertEqual(stack.audit.list()[0].outcome, AuditOutcome.FAILURE)

    def test_idempotency_body_limit_returns_413(self) -> None:
        stack = build_stack(
            config=MiddlewareConfig(max_body_bytes=8),
        )

        status, _headers, body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            raw_body=b"0123456789",
            headers={
                "X-API-Key": stack.key,
                "Idempotency-Key": "large-body",
            },
        )

        self.assertEqual(status, 413)
        error = response_json(body)["error"]
        self.assertEqual(error["code"], "PAYLOAD_TOO_LARGE")
        self.assertEqual(error["details"], {"max_body_bytes": 8})
        self.assertNotIn("0123456789", body.decode("utf-8"))
        self.assertEqual(stack.app.calls, 0)
        self.assertEqual(stack.audit.list()[0].outcome, AuditOutcome.FAILURE)

    def test_invalid_content_length_returns_400(self) -> None:
        stack = build_stack()

        status, _headers, body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            raw_body=b"{}",
            content_length="not-a-number",
            headers={
                "X-API-Key": stack.key,
                "Idempotency-Key": "bad-length",
            },
        )

        self.assertEqual(status, 400)
        self.assertEqual(
            response_json(body)["error"]["code"],
            "INVALID_CONTENT_LENGTH",
        )
        self.assertEqual(stack.app.calls, 0)
        self.assertEqual(stack.audit.list()[0].outcome, AuditOutcome.FAILURE)


class MiddlewarePlatformTests(unittest.TestCase):
    def test_all_switches_off_passes_through_with_request_context(self) -> None:
        stack = build_stack(
            config=MiddlewareConfig(
                auth_enabled=False,
                rate_limit_enabled=False,
                idempotency_enabled=False,
                audit_enabled=False,
            )
        )

        status, headers, body = invoke(
            stack.middleware,
            "GET",
            "/unmapped",
        )

        self.assertEqual(status, 200)
        self.assertTrue(headers["x-request-id"])
        self.assertEqual(
            response_json(body)["request_id"],
            headers["x-request-id"],
        )
        self.assertEqual(len(stack.limiter), 0)
        self.assertEqual(len(stack.idempotency), 0)
        self.assertEqual(len(stack.audit), 0)

    def test_downstream_write_callable_is_supported(self) -> None:
        stack = build_stack(app=FakeWSGIApp(use_write=True))

        status, headers, body = invoke(
            stack.middleware,
            "GET",
            "/api/v1/workflows",
            headers={"X-API-Key": stack.key},
        )

        self.assertEqual(status, 200)
        self.assertEqual(response_json(body)["principal"], "alice")
        self.assertTrue(headers["x-request-id"])

    def test_invalid_http_method_returns_400_without_calling_downstream(self) -> None:
        stack = build_stack()

        status, _headers, body = invoke(
            stack.middleware,
            "BAD METHOD",
            "/api/v1/workflows",
            headers={"X-API-Key": stack.key},
        )

        self.assertEqual(status, 400)
        self.assertEqual(
            response_json(body)["error"]["code"],
            "INVALID_REQUEST_METHOD",
        )
        self.assertEqual(stack.app.calls, 0)
        self.assertEqual(stack.audit.list()[0].outcome, AuditOutcome.FAILURE)

    def test_audit_events_exclude_credentials_query_and_body(self) -> None:
        stack = build_stack(app=FakeWSGIApp(statuses=(201,)))
        secrets = (
            stack.key,
            "super-query-secret",
            "db-body-secret",
            "idem-hidden-secret",
        )

        status, _headers, _body = invoke(
            stack.middleware,
            "POST",
            "/api/v1/workflows",
            body={"password": "db-body-secret", "name": "orders"},
            query_string="access_token=super-query-secret",
            headers={
                "X-API-Key": stack.key,
                "Idempotency-Key": "idem-hidden-secret",
            },
        )

        self.assertEqual(status, 201)
        serialized = json.dumps(
            [event.to_dict() for event in stack.audit.list()],
            ensure_ascii=False,
        )
        for secret in secrets:
            self.assertNotIn(secret, serialized)
        event = stack.audit.list()[0]
        self.assertEqual(event.metadata["path"], "/api/v1/workflows")
        stack.audit.verify_chain()

    def test_configuration_and_scope_rule_validation(self) -> None:
        with self.assertRaises(MiddlewareConfigurationError):
            ScopeRule("BAD METHOD", "/x", "x:read")
        with self.assertRaises(MiddlewareConfigurationError):
            ScopeRule("GET", "relative", "x:read")
        with self.assertRaises(MiddlewareConfigurationError):
            ScopeRule("GET", "/x/{unclosed", "x:read")
        with self.assertRaises(MiddlewareConfigurationError):
            ScopeRule("GET", "/x", "invalid-scope")
        with self.assertRaises(MiddlewareConfigurationError):
            MiddlewareConfig(auth_enabled="yes")  # type: ignore[arg-type]
        with self.assertRaises(MiddlewareConfigurationError):
            MiddlewareConfig(max_body_bytes=0)
        with self.assertRaises(MiddlewareConfigurationError):
            FlowForgeMiddleware(FakeWSGIApp())

        pass_through = create_middleware(
            FakeWSGIApp(),
            config=MiddlewareConfig(
                auth_enabled=False,
                rate_limit_enabled=False,
                idempotency_enabled=False,
                audit_enabled=False,
            ),
        )
        self.assertIsInstance(pass_through, FlowForgeMiddleware)


if __name__ == "__main__":
    unittest.main()
