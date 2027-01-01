"""Tests for WebhookService CRUD, rotation, ping, and state portability."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.webhooks import (
    DeliveryStatus,
    DuplicateEndpointError,
    EndpointNotFoundError,
    InvalidEndpointError,
    InvalidWebhookUrlError,
    RetryPolicy,
    STATE_FORMAT,
    STATE_SCHEMA_VERSION,
    SecretNotFoundError,
    WebhookEndpoint,
    WebhookEvent,
    WebhookResponse,
    WebhookService,
    WebhookStateError,
    WebhookValidationError,
    parse_signature_header,
    verify_signature,
)
from flowforge.webhooks.service import InMemorySecretStore

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, current: datetime = NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> datetime:
        self.current += timedelta(seconds=seconds)
        return self.current


class FakeTransport:
    def __init__(self, responses: list[object] | None = None) -> None:
        self.responses = list(responses or [])
        self.requests: list[object] = []

    def __call__(self, request: object) -> object:
        self.requests.append(request)
        if self.responses:
            return self.responses.pop(0)
        return WebhookResponse(200, {}, b"ok")


def make_service(
    *,
    secrets: dict[str, str] | None = None,
    responses: list[object] | None = None,
    allow_private: bool = False,
    **kwargs: object,
) -> tuple[WebhookService, FakeTransport, FakeClock, InMemorySecretStore]:
    transport = FakeTransport(responses)
    clock = FakeClock()
    secrets = {"secret-1": "s3cr3t"} if secrets is None else secrets
    store = InMemorySecretStore(secrets)
    service = WebhookService(
        transport=transport,
        clock=clock,
        secret_store=store,
        allow_private_networks=allow_private,
        **kwargs,
    )
    return service, transport, clock, store


def create_endpoint(service: WebhookService, endpoint_id: str = "ep-1", **kwargs: object) -> WebhookEndpoint:
    values: dict[str, object] = {
        "tenant_id": "tenant-1",
        "url": "https://hooks.example.com/events",
        "event_patterns": ("workflow.*",),
        "secret_id": "secret-1",
    }
    values.update(kwargs)
    return service.create_endpoint(endpoint_id, **values)  # type: ignore[arg-type]


class SecretStoreTests(unittest.TestCase):
    def test_round_trip_and_repr_redaction(self) -> None:
        store = InMemorySecretStore({"secret-1": "top-secret-value"})
        self.assertEqual(store.get("secret-1"), "top-secret-value")
        self.assertIn("secret-1", store)
        self.assertIn("secret-1", repr(store))
        self.assertNotIn("top-secret-value", repr(store))
        self.assertEqual(store.ids(), ("secret-1",))
        self.assertEqual(len(store), 1)
        store.put("secret-2", "other")
        self.assertTrue(store.delete("secret-2"))
        self.assertFalse(store.delete("secret-2"))
        with self.assertRaises(SecretNotFoundError):
            store.get("missing")

    def test_validation(self) -> None:
        store = InMemorySecretStore()
        with self.assertRaises(WebhookValidationError):
            store.set("", "value")
        with self.assertRaises(WebhookValidationError):
            store.set("bad id", "value")
        with self.assertRaises(WebhookValidationError):
            store.set("secret-1", "")
        with self.assertRaises(WebhookValidationError):
            InMemorySecretStore(["not", "mapping"])  # type: ignore[arg-type]


class EndpointCrudTests(unittest.TestCase):
    def test_create_get_find_list_update_enable_disable_delete(self) -> None:
        service, _, _, _ = make_service()
        endpoint = create_endpoint(
            service,
            headers={"X-Custom": "value"},
            timeout_seconds=15,
            max_attempts=4,
        )
        self.assertEqual(endpoint.id, "ep-1")
        self.assertEqual(service.get_endpoint("ep-1"), endpoint)
        self.assertEqual(service.require_endpoint("ep-1"), endpoint)
        self.assertEqual(service.find_endpoint("ep-1"), endpoint)
        self.assertIsNone(service.find_endpoint("missing"))
        self.assertEqual(service.list_endpoints(), (endpoint,))
        updated = service.update_endpoint(
            "ep-1",
            url="https://hooks.example.com/v2",
            event_patterns=("workflow.*", "run.*"),
            headers={"X-New": "value"},
            timeout_seconds=20,
            max_attempts=6,
        )
        self.assertEqual(updated.url, "https://hooks.example.com/v2")
        self.assertEqual(updated.event_patterns, ("workflow.*", "run.*"))
        self.assertEqual(updated.headers["X-New"], "value")
        self.assertEqual(updated.timeout_seconds, 20.0)
        self.assertEqual(updated.max_attempts, 6)
        disabled = service.disable_endpoint("ep-1")
        self.assertFalse(disabled.enabled)
        self.assertEqual(service.list_endpoints(enabled=False), (disabled,))
        self.assertEqual(service.list_endpoints(enabled=True), ())
        enabled = service.enable_endpoint("ep-1")
        self.assertTrue(enabled.enabled)
        removed = service.delete_endpoint("ep-1")
        self.assertEqual(removed.id, "ep-1")
        with self.assertRaises(EndpointNotFoundError):
            service.get_endpoint("ep-1")
        with self.assertRaises(EndpointNotFoundError):
            service.delete_endpoint("ep-1")

    def test_create_with_generated_id_and_secret(self) -> None:
        ids = iter(["ep-generated"])
        service, _, _, store = make_service(id_factory=lambda: next(ids))
        endpoint = service.create_endpoint(
            tenant_id="tenant-1",
            url="https://hooks.example.com/events",
            secret="generated-secret",
        )
        self.assertEqual(endpoint.id, "ep-generated")
        self.assertTrue(endpoint.secret_id.startswith("whs_"))
        self.assertEqual(store.get(endpoint.secret_id), "generated-secret")

    def test_create_from_model_and_duplicate(self) -> None:
        service, _, _, store = make_service()
        endpoint = WebhookEndpoint(
            "ep-model",
            "tenant-1",
            "https://hooks.example.com/events",
            ("*",),
            "secret-1",
            created_at=NOW,
        )
        self.assertEqual(service.create_endpoint(endpoint), endpoint)
        with self.assertRaises(DuplicateEndpointError):
            service.create_endpoint(endpoint)
        with self.assertRaises(DuplicateEndpointError):
            create_endpoint(service, "ep-model")
        _ = store

    def test_create_validation_matrix(self) -> None:
        service, _, _, store = make_service()
        cases: tuple[tuple[tuple[object, ...], dict[str, object]], ...] = (
            (("ep-1",), {"tenant_id": "tenant-1", "url": "ftp://example.com", "secret_id": "secret-1"}),
            (("ep-1",), {"tenant_id": "tenant-1", "url": "http://127.0.0.1/hook", "secret_id": "secret-1"}),
            (("ep-1",), {"tenant_id": "tenant-1", "url": "https://example.com/hook", "secret_id": "missing"}),
            (("ep-1",), {"tenant_id": "tenant-1", "url": "https://example.com/hook"}),
            (("ep-1",), {"tenant_id": "", "url": "https://example.com/hook", "secret_id": "secret-1"}),
            (("ep-1",), {"tenant_id": "tenant-1", "url": "https://example.com/hook", "secret_id": "secret-1", "event_patterns": ("bad pattern",)}),
            (("ep-1",), {"tenant_id": "tenant-1", "url": "https://example.com/hook", "secret_id": "secret-1", "event_patterns": "workflow.*"}),
            (("ep-1",), {"tenant_id": "tenant-1", "url": "https://example.com/hook", "secret_id": "secret-1", "headers": {"Bad Header": "x"}}),
            (("ep-1",), {"tenant_id": "tenant-1", "url": "https://example.com/hook", "secret_id": "secret-1", "timeout_seconds": 0}),
            (("ep-1",), {"tenant_id": "tenant-1", "url": "https://example.com/hook", "secret_id": "secret-1", "max_attempts": 0}),
            (("ep-1",), {"tenant_id": "tenant-1", "url": "https://example.com/hook", "secret_id": "secret-1", "enabled": "yes"}),
        )
        for args, kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(WebhookValidationError):
                    service.create_endpoint(*args, **kwargs)  # type: ignore[arg-type]
        with self.assertRaises(InvalidEndpointError):
            service.create_endpoint("ep-missing", "tenant-1")
        self.assertEqual(len(store), 1)

    def test_create_with_private_allowed(self) -> None:
        service, _, _, _ = make_service(allow_private=True)
        endpoint = create_endpoint(service, url="http://127.0.0.1:9000/hook")
        self.assertEqual(endpoint.url, "http://127.0.0.1:9000/hook")

    def test_update_validation_and_atomicity(self) -> None:
        service, _, _, _ = make_service()
        original = create_endpoint(service)
        for kwargs in (
            {"url": "ftp://example.com"},
            {"url": "http://10.0.0.1/hook"},
            {"event_patterns": ("Bad",)},
            {"event_patterns": "workflow.*"},
            {"headers": {"Host": "evil"}},
            {"timeout_seconds": -1},
            {"max_attempts": 99},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(WebhookValidationError):
                    service.update_endpoint("ep-1", **kwargs)  # type: ignore[arg-type]
                self.assertEqual(service.get_endpoint("ep-1"), original)
        with self.assertRaises(EndpointNotFoundError):
            service.update_endpoint("missing", url="https://example.com")

    def test_list_filters_by_tenant(self) -> None:
        service, _, _, _ = make_service()
        first = create_endpoint(service, "ep-1", tenant_id="tenant-1", secret_id="secret-1")
        second = create_endpoint(service, "ep-2", tenant_id="tenant-2", secret_id="secret-1")
        self.assertEqual(service.list_endpoints(), (first, second))
        self.assertEqual(service.list_endpoints(tenant_id="tenant-1"), (first,))
        self.assertEqual(service.list_endpoints(tenant_id="tenant-2"), (second,))


class SecretRotationTests(unittest.TestCase):
    def test_rotate_default_with_dual_signing_window(self) -> None:
        service, transport, clock, store = make_service()
        endpoint = create_endpoint(service)
        rotated = service.rotate_secret(
            "ep-1",
            "brand-new-secret",
            rotation_window_seconds=3600,
        )
        self.assertEqual(rotated.secret_id, endpoint.secret_id)
        self.assertIsNotNone(rotated.previous_secret_id)
        self.assertEqual(rotated.rotation_until, NOW + timedelta(seconds=3600))
        self.assertEqual(store.get(rotated.secret_id), "brand-new-secret")
        self.assertEqual(store.get(rotated.previous_secret_id or ""), "s3cr3t")
        service.dispatch_event(WebhookEvent("ev-1", "workflow.created", "tenant-1", {}, NOW))
        delivery = service.deliver_due()[0]
        self.assertEqual(delivery.status, DeliveryStatus.DELIVERED)
        request = transport.requests[-1]
        header = request.header("X-FlowForge-Signature")  # type: ignore[attr-defined]
        self.assertEqual(len(parse_signature_header(header or "")[1]), 2)
        self.assertTrue(verify_signature(request.body, header or "", "brand-new-secret", now=NOW))  # type: ignore[attr-defined]
        self.assertTrue(verify_signature(request.body, header or "", "s3cr3t", now=NOW))  # type: ignore[attr-defined]
        clock.advance(3601)
        service.dispatch_event(WebhookEvent("ev-2", "workflow.created", "tenant-1", {}, clock()))
        service.deliver_due()
        later = transport.requests[-1]
        later_header = later.header("X-FlowForge-Signature")  # type: ignore[attr-defined]
        self.assertEqual(len(parse_signature_header(later_header or "")[1]), 1)

    def test_rotate_with_new_secret_id(self) -> None:
        service, _, _, store = make_service()
        create_endpoint(service)
        rotated = service.rotate_secret(
            "ep-1",
            "new-secret",
            new_secret_id="secret-2",
        )
        self.assertEqual(rotated.secret_id, "secret-2")
        self.assertEqual(rotated.previous_secret_id, "secret-1")
        self.assertEqual(store.get("secret-2"), "new-secret")
        self.assertEqual(store.get("secret-1"), "s3cr3t")
        self.assertEqual(rotated.rotation_until, NOW + timedelta(days=1))

    def test_rotate_same_new_id_preserves_previous_under_generated_id(self) -> None:
        service, _, _, store = make_service()
        create_endpoint(service)
        rotated = service.rotate_secret(
            "ep-1",
            "new-secret",
            new_secret_id="secret-1",
        )
        self.assertEqual(rotated.secret_id, "secret-1")
        self.assertNotEqual(rotated.previous_secret_id, "secret-1")
        self.assertEqual(store.get("secret-1"), "new-secret")
        self.assertEqual(store.get(rotated.previous_secret_id or ""), "s3cr3t")

    def test_rotate_until_and_finish(self) -> None:
        service, _, clock, _ = make_service()
        create_endpoint(service)
        until = NOW + timedelta(minutes=10)
        rotated = service.rotate_secret("ep-1", "next", rotation_until=until)
        self.assertEqual(rotated.rotation_until, until)
        finished = service.finish_secret_rotation("ep-1")
        self.assertIsNone(finished.previous_secret_id)
        self.assertIsNone(finished.rotation_until)
        self.assertEqual(service.complete_secret_rotation("ep-1"), finished)
        _ = clock

    def test_rotate_validation_matrix(self) -> None:
        service, _, _, _ = make_service()
        create_endpoint(service)
        cases = (
            {"new_secret": ""},
            {"new_secret": "next", "rotation_window_seconds": 0},
            {"new_secret": "next", "rotation_window_seconds": -5},
            {"new_secret": "next", "rotation_window_seconds": True},
            {"new_secret": "next", "rotation_until": NOW - timedelta(seconds=1)},
            {"new_secret": "next", "rotation_window_seconds": 10, "rotation_until": NOW + timedelta(seconds=10)},
            {"new_secret": "next", "new_secret_id": "bad id"},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(WebhookValidationError):
                    service.rotate_secret("ep-1", **kwargs)  # type: ignore[arg-type]
        with self.assertRaises(EndpointNotFoundError):
            service.rotate_secret("missing", "next")

    def test_rotation_keeps_old_secret_accessible_until_finished(self) -> None:
        service, _, _, store = make_service()
        create_endpoint(service)
        rotated = service.rotate_secret("ep-1", "next")
        previous_id = rotated.previous_secret_id or ""
        self.assertEqual(store.get(previous_id), "s3cr3t")
        service.finish_secret_rotation("ep-1")
        self.assertEqual(store.get(previous_id), "s3cr3t")


class TestPingAndDispatchTests(unittest.TestCase):
    def test_ping_queues_direct_delivery_bypassing_filters(self) -> None:
        service, _, _, _ = make_service()
        create_endpoint(service, event_patterns=("run.*",))
        result = service.test_ping("ep-1", payload={"extra": 1})
        self.assertEqual(result.event.type, "webhook.ping")
        self.assertEqual(result.matched_endpoint_ids, ("ep-1",))
        self.assertEqual(len(result.deliveries), 1)
        self.assertEqual(result.deliveries[0].status, DeliveryStatus.PENDING)
        self.assertEqual(result.event.payload["extra"], 1)
        self.assertEqual(result.event.payload["endpoint_id"], "ep-1")
        self.assertIn("sent_at", result.event.payload)

    def test_ping_deliver_true_and_aliases(self) -> None:
        service, transport, _, _ = make_service()
        create_endpoint(service)
        result = service.test_ping("ep-1", deliver=True)
        self.assertEqual(result.deliveries[0].status, DeliveryStatus.DELIVERED)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(service.ping_endpoint("ep-1").event.type, "webhook.ping")
        self.assertEqual(service.send_test_ping("ep-1").event.type, "webhook.ping")
        self.assertEqual(service.ping("ep-1").event.type, "webhook.ping")

    def test_ping_validation(self) -> None:
        service, _, _, _ = make_service()
        create_endpoint(service)
        with self.assertRaises(WebhookValidationError):
            service.test_ping("ep-1", payload=["not", "mapping"])  # type: ignore[arg-type]
        with self.assertRaises(EndpointNotFoundError):
            service.test_ping("missing")

    def test_dispatch_event_filters_endpoints(self) -> None:
        service, transport, _, _ = make_service()
        create_endpoint(service, "ep-match")
        create_endpoint(service, "ep-disabled", enabled=False)
        create_endpoint(service, "ep-other", tenant_id="tenant-2", secret_id="secret-1")
        create_endpoint(service, "ep-nonmatch", event_patterns=("run.*",))
        event = WebhookEvent("ev-1", "workflow.created", "tenant-1", {"a": 1}, NOW)
        result = service.dispatch_event(event)
        self.assertEqual(result.matched_endpoint_ids, ("ep-match",))
        done = service.deliver_due()
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0].status, DeliveryStatus.DELIVERED)
        self.assertEqual(len(transport.requests), 1)


class StatePortabilityTests(unittest.TestCase):
    def _populated_service(self) -> tuple[WebhookService, FakeTransport, WebhookEvent]:
        service, transport, _, _ = make_service(secrets={"secret-1": "s3cr3t"})
        create_endpoint(service, headers={"X-Custom": "value"})
        event = WebhookEvent("ev-1", "workflow.created", "tenant-1", {"z": 1, "a": 2}, NOW, "idem-1")
        service.dispatch_event(event)
        service.deliver_due()
        return service, transport, event

    def test_export_contains_secret_ids_but_no_raw_secret(self) -> None:
        service, _, _ = self._populated_service()
        state = service.export_state()
        self.assertEqual(state["format"], STATE_FORMAT)
        self.assertEqual(state["version"], STATE_SCHEMA_VERSION)
        self.assertEqual(state["secret_ids"], ["secret-1"])
        rendered = json.dumps(state)
        self.assertNotIn("s3cr3t", rendered)
        self.assertIn("secret-1", rendered)
        json_text = service.export_state_json(indent=2)
        self.assertNotIn("s3cr3t", json_text)
        self.assertEqual(json.loads(json_text), state)

    def test_export_import_round_trip_json_and_bytes(self) -> None:
        service, _, _ = self._populated_service()
        exported = service.export_state()
        json_text = service.export_state_json()
        for payload in (exported, json_text, json_text.encode("utf-8"), bytearray(json_text.encode("utf-8"))):
            with self.subTest(payload_type=type(payload).__name__):
                target, _, _, _ = make_service(secrets={"secret-1": "s3cr3t"})
                target.import_state(payload)
                self.assertEqual(target.get_endpoint("ep-1"), service.get_endpoint("ep-1"))
                self.assertEqual(target.store.list_events(), service.store.list_events())
                self.assertEqual(target.store.list_deliveries(), service.store.list_deliveries())
                self.assertEqual(target.dispatcher.retry_policy, service.dispatcher.retry_policy)
                self.assertEqual(target.stats().counts, service.stats().counts)

    def test_round_trip_preserves_retry_policy(self) -> None:
        policy = RetryPolicy(base_delay_seconds=2, max_delay_seconds=20, max_attempts=4, retryable_status_codes=frozenset({408, 503}))
        service, _, _, _ = make_service(retry_policy=policy)
        create_endpoint(service)
        target, _, _, _ = make_service(secrets={"secret-1": "s3cr3t"})
        target.import_state(service.export_state())
        self.assertEqual(target.dispatcher.retry_policy, policy)

    def test_import_replace_removes_existing_state(self) -> None:
        source, _, _ = self._populated_service()
        target, _, _, _ = make_service(secrets={"secret-1": "s3cr3t", "secret-old": "old"})
        target.create_endpoint(
            "ep-old",
            "tenant-9",
            "https://old.example.com/hook",
            secret_id="secret-old",
        )
        target.import_state(source.export_state(), replace=True)
        self.assertIsNone(target.find_endpoint("ep-old"))
        self.assertEqual(target.get_endpoint("ep-1").id, "ep-1")
        self.assertEqual(len(target.store), 1)

    def test_import_merge_adds_without_duplication(self) -> None:
        service, _, _, _ = make_service(secrets={"secret-1": "s3cr3t"})
        create_endpoint(service, "ep-1")
        state = service.export_state()
        create_endpoint(service, "ep-2")
        service.import_state(state, replace=False)
        self.assertEqual({endpoint.id for endpoint in service.list_endpoints()}, {"ep-1", "ep-2"})
        service.import_state(state, replace=False)
        self.assertEqual({endpoint.id for endpoint in service.list_endpoints()}, {"ep-1", "ep-2"})

    def test_merge_conflict_rolls_back(self) -> None:
        service, _, _, _ = make_service(secrets={"secret-1": "s3cr3t"})
        create_endpoint(service, "ep-1")
        before = service.list_endpoints()
        state = service.export_state()
        state["endpoints"][0]["url"] = "https://changed.example.com/hook"
        with self.assertRaises(WebhookStateError):
            service.import_state(state, replace=False)
        self.assertEqual(service.list_endpoints(), before)

    def test_corruption_rejection_matrix(self) -> None:
        service, _, _ = self._populated_service()
        base = service.export_state()

        def mutate(change: object) -> object:
            data = json.loads(json.dumps(base))
            change(data)  # type: ignore[operator]
            return data

        payloads: list[object] = [
            "not json",
            "{",
            "[]",
            "null",
            b"\xff",
            42,
            mutate(lambda d: d.pop("format")),
            mutate(lambda d: d.update(format="wrong")),
            mutate(lambda d: d.update(version=99)),
            mutate(lambda d: d.update(version=True)),
            mutate(lambda d: d.update(extra=True)),
            mutate(lambda d: d.update(endpoints={})),
            mutate(lambda d: d.update(events={})),
            mutate(lambda d: d.update(deliveries={})),
            mutate(lambda d: d.update(secret_ids="secret-1")),
            mutate(lambda d: d.update(secret_ids=["bad id"])),
            mutate(lambda d: d.update(secret_ids=["secret-1", "secret-1"])),
            mutate(lambda d: d.update(secret_ids=[])),
            mutate(lambda d: d.update(secret_ids=["missing"])),
            mutate(lambda d: d["endpoints"][0].update(unknown=True)),
            mutate(lambda d: d["endpoints"][0].update(url="ftp://example.com")),
            mutate(lambda d: d["endpoints"][0].update(url="http://127.0.0.1/hook")),
            mutate(lambda d: d["endpoints"][0].update(id="bad id")),
            mutate(lambda d: d["endpoints"][0].update(event_patterns=("Bad",))),
            mutate(lambda d: d["endpoints"].append(dict(d["endpoints"][0]))),
            mutate(lambda d: d["events"][0].update(type="Bad")),
            mutate(lambda d: d["events"][0].update(unknown=True)),
            mutate(lambda d: d["events"].append(dict(d["events"][0]))),
            mutate(lambda d: d["deliveries"][0].update(status="bad")),
            mutate(lambda d: d["deliveries"][0].update(unknown=True)),
            mutate(lambda d: d["deliveries"][0].update(endpoint_id="missing")),
            mutate(lambda d: d["deliveries"][0].update(event_id="missing")),
            mutate(lambda d: d["deliveries"][0].update(attempts=[{"number": 2}])),
            mutate(lambda d: d["deliveries"].append(dict(d["deliveries"][0]))),
            mutate(lambda d: d.update(retry_policy={"max_attempts": 0})),
            mutate(lambda d: d.update(retry_policy={"unknown": 1})),
            '{"format":"flowforge.webhooks.state","format":"flowforge.webhooks.state"}',
        ]
        for index, payload in enumerate(payloads):
            with self.subTest(index=index, payload=payload):
                with self.assertRaises(WebhookStateError):
                    service.import_state(payload)  # type: ignore[arg-type]

    def test_corrupt_import_leaves_state_atomic(self) -> None:
        service, _, _ = self._populated_service()
        before_endpoints = service.list_endpoints()
        before_deliveries = service.store.list_deliveries()
        state = service.export_state()
        state["deliveries"][0]["endpoint_id"] = "missing"
        with self.assertRaises(WebhookStateError):
            service.import_state(state)
        self.assertEqual(service.list_endpoints(), before_endpoints)
        self.assertEqual(service.store.list_deliveries(), before_deliveries)

    def test_import_validation_of_replace_and_constructor(self) -> None:
        service, _, _, _ = make_service()
        with self.assertRaises(WebhookValidationError):
            service.import_state(service.export_state(), replace="yes")  # type: ignore[arg-type]
        with self.assertRaises(WebhookValidationError):
            WebhookService(secret_store=42)  # type: ignore[arg-type]
        with self.assertRaises(WebhookValidationError):
            WebhookService(transport=object(), secret_store={})  # type: ignore[arg-type]
        with self.assertRaises(WebhookValidationError):
            WebhookService(id_factory="not-callable")  # type: ignore[arg-type]
        with self.assertRaises(WebhookValidationError):
            WebhookService(dispatcher=object(), secret_store={})  # type: ignore[arg-type]

    def test_secret_store_mapping_support(self) -> None:
        secrets = {"secret-1": "s3cr3t"}
        transport = FakeTransport()
        service = WebhookService(transport=transport, clock=FakeClock(), secret_store=secrets)
        create_endpoint(service)
        service.rotate_secret("ep-1", "new-secret", new_secret_id="secret-2")
        self.assertEqual(secrets["secret-2"], "new-secret")
        service.dispatch_event(WebhookEvent("ev-1", "workflow.created", "tenant-1", {}, NOW))
        service.deliver_due()
        self.assertEqual(service.stats().delivered, 1)

    def test_read_only_secret_store_rejects_rotation(self) -> None:
        from types import MappingProxyType

        service = WebhookService(
            transport=FakeTransport(),
            clock=FakeClock(),
            secret_store=MappingProxyType({"secret-1": "s3cr3t"}),
        )
        create_endpoint(service)
        with self.assertRaises(WebhookValidationError):
            service.rotate_secret("ep-1", "new")

    def test_import_can_restore_rotation_state(self) -> None:
        service, _, _, store = make_service()
        create_endpoint(service)
        rotated = service.rotate_secret("ep-1", "new", rotation_window_seconds=100)
        state = service.export_state()
        target, _, _, _ = make_service(secrets={rotated.secret_id: "new", rotated.previous_secret_id or "": "s3cr3t"})
        target.import_state(state)
        restored = target.get_endpoint("ep-1")
        self.assertEqual(restored.previous_secret_id, rotated.previous_secret_id)
        self.assertEqual(restored.rotation_until, rotated.rotation_until)
        self.assertEqual(store.get(rotated.previous_secret_id or ""), "s3cr3t")


if __name__ == "__main__":
    unittest.main()
