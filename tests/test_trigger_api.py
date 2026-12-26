"""Standard-library tests for the v0.2 scheduling and trigger API."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import unittest
from datetime import datetime, timezone
from typing import Any

from flowforge import (
    HandlerRegistry,
    InMemoryOutbox,
    InMemoryRunRepository,
    InMemoryWorkflowRepository,
    WorkflowRunner,
    WorkflowService,
    create_wsgi_app,
    register_builtin_nodes,
)
from flowforge.triggers import RunQueue


def workflow_payload(workflow_id: str = "orders") -> dict[str, Any]:
    return {
        "id": workflow_id,
        "name": "Orders",
        "version": "1",
        "nodes": [
            {"id": "start", "type": "trigger", "config": {"kind": "manual"}},
        ],
        "edges": [],
    }


def make_service(*, run_queue: RunQueue | None = None) -> WorkflowService:
    registry = register_builtin_nodes(HandlerRegistry())
    runner = WorkflowRunner(registry)
    workflows = InMemoryWorkflowRepository()
    outbox = InMemoryOutbox()
    runs = InMemoryRunRepository(outbox)
    return WorkflowService(
        workflows,
        runner,
        registry,
        run_repository=runs,
        outbox=outbox,
        run_queue=run_queue,
    )


def invoke_wsgi(
    application: Any,
    method: str,
    path: str,
    *,
    body: Any | None = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
    query_string: str = "",
) -> tuple[int, dict[str, str], bytes]:
    if raw_body is not None:
        request_body = raw_body
    elif body is not None:
        request_body = json.dumps(body).encode("utf-8")
    else:
        request_body = b""
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query_string,
        "wsgi.input": io.BytesIO(request_body),
        "wsgi.url_scheme": "http",
        "SERVER_NAME": "testserver",
        "SERVER_PORT": "80",
        "CONTENT_LENGTH": str(len(request_body)),
    }
    for name, value in (headers or {}).items():
        key = name.upper().replace("-", "_")
        if key not in {"CONTENT_TYPE", "CONTENT_LENGTH"}:
            key = f"HTTP_{key}"
        environ[key] = value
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


def response_json(body: bytes) -> Any:
    return json.loads(body.decode("utf-8"))


def sign_webhook(
    secret: str,
    body: bytes,
    timestamp: str | None = None,
) -> str:
    content = body
    if timestamp is not None:
        content = timestamp.encode("utf-8") + b"." + body
    digest = hmac.new(
        secret.encode("utf-8"),
        content,
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


class ScheduleApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()
        self.app = create_wsgi_app(self.service)

    def _create_schedule(self, **overrides: Any) -> tuple[int, dict[str, str], bytes]:
        payload: dict[str, Any] = {
            "schedule_id": "every-5m",
            "workflow_id": "orders",
            "cron": "*/5 * * * *",
            "timezone": "UTC",
        }
        payload.update(overrides)
        return invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/schedules",
            body=payload,
        )

    def test_schedule_crud_enable_disable_and_list(self) -> None:
        status, _headers, body = self._create_schedule(
            schedule_id="shanghai-9",
            cron="0 9 * * *",
            timezone="Asia/Shanghai",
            misfire_policy="fire_once",
            max_concurrent=2,
        )
        schedule = response_json(body)
        self.assertEqual(status, 201)
        self.assertEqual(schedule["schedule_id"], "shanghai-9")
        self.assertEqual(schedule["cron"], "0 9 * * *")
        self.assertEqual(schedule["timezone"], "Asia/Shanghai")
        self.assertEqual(schedule["misfire_policy"], "fire_once")
        self.assertEqual(schedule["max_concurrent"], 2)
        self.assertTrue(schedule["enabled"])

        status, _headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/schedules/shanghai-9",
        )
        self.assertEqual(status, 200)
        self.assertEqual(response_json(body)["schedule_id"], "shanghai-9")

        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/schedules/shanghai-9/disable",
        )
        self.assertEqual(status, 200)
        self.assertFalse(response_json(body)["enabled"])

        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/schedules/shanghai-9/enable",
        )
        self.assertEqual(status, 200)
        self.assertTrue(response_json(body)["enabled"])

        status, _headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/schedules",
            query_string="limit=1&offset=0",
        )
        page = response_json(body)
        self.assertEqual(status, 200)
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["items"][0]["schedule_id"], "shanghai-9")

        status, _headers, body = invoke_wsgi(
            self.app,
            "DELETE",
            "/api/v1/schedules/shanghai-9",
        )
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")

        status, _headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/schedules/shanghai-9",
        )
        self.assertEqual(status, 404)
        self.assertEqual(response_json(body)["error"]["code"], "NOT_FOUND")

    def test_next_run_uses_schedule_timezone(self) -> None:
        status, _headers, _body = self._create_schedule(
            schedule_id="shanghai-9",
            cron="0 9 * * *",
            timezone="Asia/Shanghai",
        )
        self.assertEqual(status, 201)

        status, _headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/schedules/shanghai-9/next-run",
            query_string="now=2026-01-01T00:00:00Z",
        )
        payload = response_json(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["schedule_id"], "shanghai-9")
        self.assertEqual(payload["next_run"], "2026-01-01T01:00:00+00:00")

        invoke_wsgi(self.app, "POST", "/api/v1/schedules/shanghai-9/disable")
        status, _headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/schedules/shanghai-9/next-run",
            query_string="now=2026-01-01T00:00:00Z",
        )
        payload = response_json(body)
        self.assertEqual(status, 200)
        self.assertFalse(payload["enabled"])
        self.assertIsNone(payload["next_run"])

    def test_invalid_cron_returns_400_with_reason(self) -> None:
        status, _headers, body = self._create_schedule(cron="not-a-cron")
        error = response_json(body)["error"]
        self.assertEqual(status, 400)
        self.assertEqual(error["code"], "CRON_PARSE_ERROR")
        self.assertIn("reason", error["details"])
        self.assertIn("expected 5 fields", error["details"]["reason"])

        status, _headers, body = self._create_schedule(cron="60 * * * *")
        error = response_json(body)["error"]
        self.assertEqual(status, 400)
        self.assertEqual(error["code"], "CRON_PARSE_ERROR")
        self.assertEqual(error["details"]["field"], "minute")
        self.assertIn("reason", error["details"])

    def test_invalid_timezone_returns_400_with_reason(self) -> None:
        status, _headers, body = self._create_schedule(
            timezone="Mars/Olympus_Mons",
        )
        error = response_json(body)["error"]
        self.assertEqual(status, 400)
        self.assertEqual(error["code"], "INVALID_TIMEZONE")
        self.assertIn("Mars/Olympus_Mons", error["message"])
        self.assertIn("timezone", error["details"])

    def test_duplicate_schedule_returns_409(self) -> None:
        first, _headers, _body = self._create_schedule()
        second, _headers, body = self._create_schedule()
        self.assertEqual(first, 201)
        self.assertEqual(second, 409)
        self.assertEqual(
            response_json(body)["error"]["code"],
            "DUPLICATE_SCHEDULE",
        )

    def test_schedule_validation_errors_return_400(self) -> None:
        status, _headers, _body = self._create_schedule(workflow_id="")
        self.assertEqual(status, 400)
        status, _headers, _body = self._create_schedule(max_concurrent=0)
        self.assertEqual(status, 400)
        status, _headers, _body = self._create_schedule(
            misfire_policy="unknown",
        )
        self.assertEqual(status, 400)

    def test_unknown_schedule_operations_return_404(self) -> None:
        for method, path in (
            ("POST", "/api/v1/schedules/missing/enable"),
            ("POST", "/api/v1/schedules/missing/disable"),
            ("DELETE", "/api/v1/schedules/missing"),
            ("GET", "/api/v1/schedules/missing/next-run"),
        ):
            status, _headers, body = invoke_wsgi(self.app, method, path)
            self.assertEqual(status, 404, msg=path)
            self.assertEqual(response_json(body)["error"]["code"], "NOT_FOUND")

    def test_enqueue_due_schedules_uses_scheduler_and_queue(self) -> None:
        status, _headers, _body = self._create_schedule(
            schedule_id="every-minute",
            cron="* * * * *",
            misfire_policy="fire_once",
        )
        self.assertEqual(status, 201)
        now = datetime(2026, 1, 1, 10, 1, 0, tzinfo=timezone.utc)
        last_tick = datetime(2026, 1, 1, 10, 0, 30, tzinfo=timezone.utc)

        results = self.service.enqueue_due_schedules(
            now=now,
            last_tick=last_tick,
        )
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].duplicate)
        self.assertEqual(results[0].request.trigger_type, "schedule")
        self.assertEqual(results[0].request.workflow_id, "orders")
        self.assertEqual(
            self.service.queue_stats(),
            {"queued": 1, "running": 0, "dead": 0},
        )

        duplicate_results = self.service.enqueue_due_schedules(
            now=now,
            last_tick=last_tick,
        )
        self.assertEqual(len(duplicate_results), 1)
        self.assertTrue(duplicate_results[0].duplicate)
        self.assertEqual(
            duplicate_results[0].request.request_id,
            results[0].request.request_id,
        )
        self.assertEqual(self.service.queue_stats()["queued"], 1)


class WebhookApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()
        self.app = create_wsgi_app(self.service)

    def _register_endpoint(self, **overrides: Any) -> tuple[int, dict[str, str], bytes]:
        payload: dict[str, Any] = {
            "endpoint_id": "orders-hook",
            "workflow_id": "orders",
            "secret": "webhook-secret-value",
        }
        payload.update(overrides)
        return invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/webhooks",
            body=payload,
        )

    def _signed_headers(
        self,
        secret: str,
        body: bytes,
        *,
        idempotency_key: str | None = "hook-key-1",
        timestamp: str | None = None,
    ) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "X-Webhook-Signature": sign_webhook(secret, body, timestamp),
        }
        if timestamp is not None:
            headers["X-Webhook-Timestamp"] = timestamp
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def test_register_and_list_never_echo_secret(self) -> None:
        status, _headers, body = self._register_endpoint()
        endpoint = response_json(body)
        self.assertEqual(status, 201)
        self.assertEqual(endpoint["endpoint_id"], "orders-hook")
        self.assertEqual(endpoint["workflow_id"], "orders")
        self.assertEqual(endpoint["allowed_methods"], ["POST"])
        self.assertTrue(endpoint["require_signature"])
        self.assertNotIn("secret", endpoint)
        self.assertNotIn("webhook-secret-value", body.decode("utf-8"))

        status, _headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/webhooks",
        )
        listing = response_json(body)
        self.assertEqual(status, 200)
        self.assertEqual(listing["total"], 1)
        self.assertNotIn("secret", listing["items"][0])
        self.assertNotIn("webhook-secret-value", body.decode("utf-8"))

    def test_duplicate_endpoint_returns_409(self) -> None:
        first, _headers, _body = self._register_endpoint()
        second, _headers, body = self._register_endpoint()
        self.assertEqual(first, 201)
        self.assertEqual(second, 409)
        self.assertEqual(
            response_json(body)["error"]["code"],
            "WEBHOOK_ENDPOINT_ALREADY_EXISTS",
        )

    def test_invalid_endpoint_returns_422_without_secret(self) -> None:
        status, _headers, body = self._register_endpoint(
            allowed_methods=[],
        )
        self.assertEqual(status, 422)
        self.assertEqual(response_json(body)["error"]["code"], "VALIDATION_ERROR")
        self.assertNotIn("webhook-secret-value", body.decode("utf-8"))

    def test_signed_webhook_enqueues_and_returns_202(self) -> None:
        self._register_endpoint()
        raw_body = b'{"order_id":"ord-1"}'
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers=self._signed_headers(
                "webhook-secret-value",
                raw_body,
            ),
        )
        payload = response_json(body)
        self.assertEqual(status, 202)
        self.assertTrue(payload["request_id"])
        self.assertEqual(payload["workflow_id"], "orders")
        self.assertEqual(payload["trigger_type"], "webhook")
        self.assertFalse(payload["duplicate"])
        self.assertEqual(
            self.service.queue_stats(),
            {"queued": 1, "running": 0, "dead": 0},
        )

    def test_timestamped_signature_is_verified(self) -> None:
        self._register_endpoint()
        raw_body = b'{"order_id":"ord-2"}'
        timestamp = str(int(datetime.now(timezone.utc).timestamp()))
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers=self._signed_headers(
                "webhook-secret-value",
                raw_body,
                timestamp=timestamp,
                idempotency_key="hook-key-2",
            ),
        )
        self.assertEqual(status, 202)
        self.assertTrue(response_json(body)["request_id"])

    def test_duplicate_idempotency_key_returns_existing_request_id(self) -> None:
        self._register_endpoint()
        raw_body = b'{"order_id":"ord-3"}'
        headers = self._signed_headers(
            "webhook-secret-value",
            raw_body,
            idempotency_key="same-key",
        )
        first_status, _headers, first_body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers=headers,
        )
        second_status, _headers, second_body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers=headers,
        )
        first = response_json(first_body)
        second = response_json(second_body)
        self.assertEqual(first_status, 202)
        self.assertEqual(second_status, 202)
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(self.service.queue_stats()["queued"], 1)

    def test_duplicate_body_without_idempotency_header_is_deduplicated(self) -> None:
        self._register_endpoint()
        raw_body = b'{"order_id":"ord-4"}'
        headers = self._signed_headers(
            "webhook-secret-value",
            raw_body,
            idempotency_key=None,
        )
        first_status, _headers, first_body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers=headers,
        )
        second_status, _headers, second_body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers=headers,
        )
        self.assertEqual(first_status, 202)
        self.assertEqual(second_status, 202)
        self.assertEqual(
            response_json(first_body)["request_id"],
            response_json(second_body)["request_id"],
        )
        self.assertTrue(response_json(second_body)["duplicate"])

    def test_invalid_missing_and_expired_signatures_return_401(self) -> None:
        self._register_endpoint()
        raw_body = b'{"order_id":"ord-5"}'

        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Signature": sign_webhook("wrong-secret", raw_body),
            },
        )
        self.assertEqual(status, 401)
        self.assertEqual(response_json(body)["error"]["code"], "INVALID_SIGNATURE")
        self.assertNotIn("webhook-secret-value", body.decode("utf-8"))

        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(response_json(body)["error"]["code"], "INVALID_SIGNATURE")

        stale_timestamp = "1000000000"
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers=self._signed_headers(
                "webhook-secret-value",
                raw_body,
                timestamp=stale_timestamp,
            ),
        )
        self.assertEqual(status, 401)
        self.assertEqual(response_json(body)["error"]["code"], "REPLAY_ERROR")
        self.assertEqual(self.service.queue_stats()["queued"], 0)

    def test_disabled_and_unknown_endpoint_return_404(self) -> None:
        self._register_endpoint(enabled=False)
        raw_body = b'{"order_id":"ord-6"}'
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers=self._signed_headers("webhook-secret-value", raw_body),
        )
        self.assertEqual(status, 404)
        self.assertEqual(response_json(body)["error"]["code"], "ENDPOINT_DISABLED")

        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/missing-hook",
            raw_body=raw_body,
            headers=self._signed_headers("webhook-secret-value", raw_body),
        )
        self.assertEqual(status, 404)
        self.assertEqual(response_json(body)["error"]["code"], "NOT_FOUND")

    def test_invalid_json_and_oversized_payloads_return_expected_errors(self) -> None:
        self._register_endpoint()
        raw_body = b"not-json"
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/orders-hook",
            raw_body=raw_body,
            headers=self._signed_headers("webhook-secret-value", raw_body),
        )
        self.assertEqual(status, 400)
        self.assertEqual(response_json(body)["error"]["code"], "INVALID_PAYLOAD")

        self._register_endpoint(
            endpoint_id="tiny-hook",
            max_payload_bytes=8,
        )
        large_body = b'{"order_id":"too-large"}'
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/webhooks/tiny-hook",
            raw_body=large_body,
            headers=self._signed_headers("webhook-secret-value", large_body),
        )
        self.assertEqual(status, 413)
        self.assertEqual(response_json(body)["error"]["code"], "PAYLOAD_TOO_LARGE")

    def test_webhook_method_not_allowed_returns_405(self) -> None:
        self._register_endpoint()
        status, headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/webhooks/orders-hook",
        )
        self.assertEqual(status, 405)
        self.assertEqual(headers["allow"], "POST")
        self.assertEqual(
            response_json(body)["error"]["code"],
            "METHOD_NOT_ALLOWED",
        )

    def test_management_requires_api_key_but_receive_uses_signature(self) -> None:
        application = create_wsgi_app(self.service, api_key="api-secret")
        payload = {
            "endpoint_id": "protected-hook",
            "workflow_id": "orders",
            "secret": "webhook-secret-value",
        }
        status, _headers, _body = invoke_wsgi(
            application,
            "POST",
            "/api/v1/webhooks",
            body=payload,
        )
        self.assertEqual(status, 401)

        status, _headers, _body = invoke_wsgi(
            application,
            "POST",
            "/api/v1/webhooks",
            body=payload,
            headers={"X-API-Key": "api-secret"},
        )
        self.assertEqual(status, 201)

        raw_body = b'{"order_id":"ord-7"}'
        status, _headers, body = invoke_wsgi(
            application,
            "POST",
            "/webhooks/protected-hook",
            raw_body=raw_body,
            headers=self._signed_headers("webhook-secret-value", raw_body),
        )
        self.assertEqual(status, 202)
        self.assertTrue(response_json(body)["request_id"])

    def test_queue_full_returns_503_for_webhooks(self) -> None:
        service = make_service(run_queue=RunQueue(capacity=1))
        app = create_wsgi_app(service)
        status, _headers, _body = invoke_wsgi(
            app,
            "POST",
            "/api/v1/webhooks",
            body={
                "endpoint_id": "orders-hook",
                "workflow_id": "orders",
                "secret": "webhook-secret-value",
            },
        )
        self.assertEqual(status, 201)
        for index in range(2):
            raw_body = json.dumps({"order_id": f"ord-{index}"}).encode("utf-8")
            status, _headers, body = invoke_wsgi(
                app,
                "POST",
                "/webhooks/orders-hook",
                raw_body=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Webhook-Signature": sign_webhook(
                        "webhook-secret-value",
                        raw_body,
                    ),
                    "Idempotency-Key": f"full-{index}",
                },
            )
            if index == 0:
                self.assertEqual(status, 202)
            else:
                self.assertEqual(status, 503)
                self.assertEqual(response_json(body)["error"]["code"], "QUEUE_FULL")


class ManualTriggerAndQueueApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = make_service()
        self.app = create_wsgi_app(self.service)
        status, _headers, _body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows",
            body=workflow_payload("orders"),
        )
        self.assertEqual(status, 201)

    def test_manual_trigger_enqueues_and_queue_stats_reflect_state(self) -> None:
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows/orders/trigger",
            body={
                "inputs": {"name": "Ada"},
                "actor": "tester",
                "priority": 3,
                "idempotency_key": "manual-key-1",
            },
        )
        payload = response_json(body)
        self.assertEqual(status, 202)
        self.assertTrue(payload["request_id"])
        self.assertEqual(payload["workflow_id"], "orders")
        self.assertEqual(payload["trigger_type"], "manual")
        self.assertFalse(payload["duplicate"])

        status, _headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/queue/stats",
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            response_json(body),
            {"queued": 1, "running": 0, "dead": 0},
        )

    def test_manual_trigger_duplicate_idempotency_key(self) -> None:
        body_payload = {
            "inputs": {"name": "Ada"},
            "idempotency_key": "manual-key-dup",
        }
        first_status, _headers, first_body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows/orders/trigger",
            body=body_payload,
        )
        second_status, _headers, second_body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows/orders/trigger",
            body=body_payload,
        )
        first = response_json(first_body)
        second = response_json(second_body)
        self.assertEqual(first_status, 202)
        self.assertEqual(second_status, 202)
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(self.service.queue_stats()["queued"], 1)

    def test_manual_trigger_accepts_direct_inputs_and_empty_body(self) -> None:
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows/orders/trigger",
            body={"name": "Ada"},
        )
        self.assertEqual(status, 202)
        self.assertEqual(response_json(body)["workflow_id"], "orders")

        status, _headers, _body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows/orders/trigger",
        )
        self.assertEqual(status, 202)
        self.assertEqual(self.service.queue_stats()["queued"], 2)

    def test_manual_trigger_unknown_workflow_returns_404(self) -> None:
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows/missing/trigger",
            body={"inputs": {}},
        )
        self.assertEqual(status, 404)
        self.assertEqual(response_json(body)["error"]["code"], "NOT_FOUND")

    def test_manual_trigger_validation_errors_return_422(self) -> None:
        cases = (
            {"inputs": ["not", "an", "object"]},
            {"inputs": {}, "unknown": True},
            {"inputs": {}, "priority": True},
            {"inputs": {}, "actor": ""},
            {"inputs": {}, "request_id": 42},
        )
        for payload in cases:
            status, _headers, body = invoke_wsgi(
                self.app,
                "POST",
                "/api/v1/workflows/orders/trigger",
                body=payload,
            )
            self.assertEqual(status, 422, msg=payload)
            self.assertEqual(
                response_json(body)["error"]["code"],
                "VALIDATION_ERROR",
            )

    def test_queue_stats_method_not_allowed(self) -> None:
        status, headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/queue/stats",
        )
        self.assertEqual(status, 405)
        self.assertEqual(headers["allow"], "GET")
        self.assertEqual(
            response_json(body)["error"]["code"],
            "METHOD_NOT_ALLOWED",
        )

    def test_manual_trigger_queue_full_returns_503(self) -> None:
        service = make_service(run_queue=RunQueue(capacity=1))
        app = create_wsgi_app(service)
        invoke_wsgi(
            app,
            "POST",
            "/api/v1/workflows",
            body=workflow_payload("orders"),
        )
        for index in range(2):
            status, _headers, body = invoke_wsgi(
                app,
                "POST",
                "/api/v1/workflows/orders/trigger",
                body={
                    "inputs": {"index": index},
                    "idempotency_key": f"full-{index}",
                },
            )
            if index == 0:
                self.assertEqual(status, 202)
            else:
                self.assertEqual(status, 503)
                self.assertEqual(response_json(body)["error"]["code"], "QUEUE_FULL")


if __name__ == "__main__":
    unittest.main()
