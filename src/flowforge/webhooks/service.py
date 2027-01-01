"""High-level webhook endpoint management and portable state API."""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from datetime import datetime, timedelta
from typing import Any

from ._validation import (
    ClockLike,
    ensure_utc,
    resolve_clock,
    validate_event_pattern,
    validate_headers,
    validate_identifier,
    validate_max_attempts,
    validate_secret,
    validate_timeout,
    validate_webhook_url,
)
from .dispatcher import DispatchResult, InMemoryDeliveryStore, WebhookDispatcher
from .errors import (
    DeliveryError,
    DuplicateEndpointError,
    EndpointNotFoundError,
    InvalidEndpointError,
    SecretNotFoundError,
    WebhookStateError,
    WebhookValidationError,
)
from .models import Delivery, WebhookEndpoint, WebhookEvent
from .retry import RetryPolicy
from .secrets import InMemorySecretStore
from .state import (
    STATE_FORMAT,
    STATE_SCHEMA_VERSION,
    build_state,
    parse_state,
)

DEFAULT_ROTATION_WINDOW_SECONDS = 24 * 60 * 60


class _MissingTransport:
    def __call__(self, request: object) -> object:
        raise DeliveryError(
            "No webhook transport is configured",
            retryable=True,
            reason="transport_not_configured",
        )


class WebhookService:
    """Endpoint CRUD, secret rotation, test pings, and state portability."""

    def __init__(
        self,
        *,
        transport: Callable[[Any], Any] | None = None,
        clock: ClockLike | None = None,
        secret_store: InMemorySecretStore | MutableMapping[str, str] | None = None,
        retry_policy: RetryPolicy | None = None,
        rng: Any = None,
        failure_threshold: int = 5,
        circuit_open_seconds: float = 60.0,
        allow_private_networks: bool = False,
        dispatcher: WebhookDispatcher | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._clock = resolve_clock(clock)
        if secret_store is None:
            self._secret_store: Any = InMemorySecretStore()
        elif isinstance(secret_store, (InMemorySecretStore, Mapping)):
            self._secret_store = secret_store
        else:
            raise WebhookValidationError(
                "secret_store must be a mapping or InMemorySecretStore",
                field="secret_store",
                reason="invalid_secret_store",
            )
        if id_factory is not None and not callable(id_factory):
            raise WebhookValidationError(
                "id_factory must be callable",
                field="id_factory",
                reason="invalid_id_factory",
            )
        self._id_factory = id_factory or (lambda: f"wh_{uuid.uuid4().hex}")
        self._lock = threading.RLock()
        self._endpoints: dict[str, WebhookEndpoint] = {}
        self.allow_private_networks = bool(allow_private_networks)
        if dispatcher is None:
            dispatcher = WebhookDispatcher(
                transport=transport if transport is not None else _MissingTransport(),
                clock=self._clock,
                retry_policy=retry_policy,
                rng=rng,
                failure_threshold=failure_threshold,
                circuit_open_seconds=circuit_open_seconds,
                allow_private_networks=self.allow_private_networks,
                secret_resolver=self._secret_get,
            )
        else:
            if not isinstance(dispatcher, WebhookDispatcher):
                raise WebhookValidationError(
                    "dispatcher must be a WebhookDispatcher",
                    field="dispatcher",
                    reason="invalid_dispatcher",
                )
            dispatcher.set_secret_resolver(self._secret_get)
            dispatcher.allow_private_networks = self.allow_private_networks
            if retry_policy is not None:
                if not isinstance(retry_policy, RetryPolicy):
                    raise WebhookValidationError(
                        "retry_policy must be a RetryPolicy",
                        field="retry_policy",
                        reason="invalid_retry_policy",
                    )
                dispatcher.retry_policy = retry_policy
        self.dispatcher = dispatcher
        self.dispatcher.set_endpoint_source(self.list_endpoints)

    @property
    def store(self) -> InMemoryDeliveryStore:
        return self.dispatcher.store

    @property
    def secret_store(self) -> Any:
        return self._secret_store

    def now(self) -> datetime:
        return self._clock()

    def _secret_get(self, secret_id: str) -> str:
        store = self._secret_store
        getter = getattr(store, "get", None)
        if callable(getter):
            try:
                value = getter(secret_id)
            except SecretNotFoundError:
                raise
            except KeyError:
                raise SecretNotFoundError(secret_id) from None
        else:
            try:
                value = store[secret_id]
            except (KeyError, TypeError):
                raise SecretNotFoundError(secret_id) from None
        if not isinstance(value, str) or not value:
            raise SecretNotFoundError(secret_id)
        return value

    def _secret_set(self, secret_id: str, secret: str) -> None:
        normalized_id = validate_identifier(secret_id, field_name="secret_id")
        normalized_secret = validate_secret(secret, field_name="secret")
        store = self._secret_store
        setter = getattr(store, "set", None)
        if callable(setter):
            setter(normalized_id, normalized_secret)
            return
        try:
            store[normalized_id] = normalized_secret
        except (TypeError, KeyError) as exc:
            raise WebhookValidationError(
                "Injected secret store is read-only",
                field="secret_store",
                reason="read_only_secret_store",
            ) from exc

    def _secret_exchange(self, secret_id: str, fallback: str | None) -> None:
        if fallback is not None:
            self._secret_set(secret_id, fallback)
            return
        self._secret_get(secret_id)

    def _secret_ids_referenced(self, endpoints: Iterable[WebhookEndpoint]) -> set[str]:
        ids: set[str] = set()
        for endpoint in endpoints:
            ids.add(endpoint.secret_id)
            if endpoint.previous_secret_id is not None:
                ids.add(endpoint.previous_secret_id)
        return ids

    def create_endpoint(
        self,
        endpoint_or_id: WebhookEndpoint | str | None = None,
        tenant_id: str | None = None,
        url: str | None = None,
        event_patterns: Iterable[str] = ("*",),
        *,
        id: str | None = None,
        secret_id: str | None = None,
        secret: str | None = None,
        enabled: bool = True,
        created_at: datetime | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 10.0,
        max_attempts: int = 5,
    ) -> WebhookEndpoint:
        """Create and register an endpoint, optionally storing its secret."""

        if isinstance(endpoint_or_id, WebhookEndpoint):
            endpoint = endpoint_or_id
            validate_webhook_url(
                endpoint.url,
                allow_private_networks=self.allow_private_networks,
            )
            self._secret_exchange(endpoint.secret_id, None)
            if endpoint.previous_secret_id is not None:
                self._secret_exchange(endpoint.previous_secret_id, None)
            with self._lock:
                if endpoint.id in self._endpoints:
                    raise DuplicateEndpointError(endpoint.id)
                self._endpoints[endpoint.id] = endpoint
                return endpoint
        endpoint_id = id if id is not None else endpoint_or_id
        if endpoint_id is None:
            endpoint_id = self._id_factory()
        if tenant_id is None or url is None:
            raise InvalidEndpointError(
                endpoint_id if endpoint_id is not None else "<new>",
                reason="missing_required_fields",
                message="tenant_id and url are required when creating an endpoint by ID",
            )
        validate_webhook_url(
            url,
            allow_private_networks=self.allow_private_networks,
        )
        if isinstance(event_patterns, (str, bytes, bytearray)):
            raise WebhookValidationError(
                "event_patterns must be an iterable of strings",
                field="event_patterns",
                reason="invalid_patterns",
            )
        patterns = tuple(validate_event_pattern(pattern) for pattern in event_patterns)
        if secret_id is None:
            if secret is None:
                raise InvalidEndpointError(endpoint_id, reason="missing_secret_id")
            secret_id = f"whs_{uuid.uuid4().hex}"
        else:
            secret_id = validate_identifier(secret_id, field_name="secret_id")
        if secret is not None:
            self._secret_set(secret_id, secret)
        else:
            try:
                self._secret_get(secret_id)
            except SecretNotFoundError as exc:
                raise InvalidEndpointError(
                    endpoint_id,
                    reason="missing_secret",
                    message=f"Webhook signing secret {secret_id!r} was not found",
                ) from exc
        endpoint = WebhookEndpoint(
            id=endpoint_id,
            tenant_id=tenant_id,
            url=url,
            event_patterns=patterns,
            secret_id=secret_id,
            enabled=enabled,
            created_at=self._clock() if created_at is None else created_at,
            headers={} if headers is None else headers,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
        )
        with self._lock:
            if endpoint.id in self._endpoints:
                raise DuplicateEndpointError(endpoint.id)
            self._endpoints[endpoint.id] = endpoint
        return endpoint

    def get_endpoint(self, endpoint_id: str) -> WebhookEndpoint:
        with self._lock:
            try:
                return self._endpoints[endpoint_id]
            except KeyError:
                raise EndpointNotFoundError(endpoint_id) from None

    def require_endpoint(self, endpoint_id: str) -> WebhookEndpoint:
        return self.get_endpoint(endpoint_id)

    def find_endpoint(self, endpoint_id: str) -> WebhookEndpoint | None:
        with self._lock:
            return self._endpoints.get(endpoint_id)

    def list_endpoints(
        self,
        *,
        tenant_id: str | None = None,
        enabled: bool | None = None,
    ) -> tuple[WebhookEndpoint, ...]:
        with self._lock:
            items = sorted(self._endpoints.values(), key=lambda item: item.id)
        if tenant_id is not None:
            items = [item for item in items if item.tenant_id == tenant_id]
        if enabled is not None:
            items = [item for item in items if item.enabled is enabled]
        return tuple(items)

    def update_endpoint(
        self,
        endpoint_id: str,
        *,
        url: str | None = None,
        event_patterns: Iterable[str] | None = None,
        enabled: bool | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        max_attempts: int | None = None,
    ) -> WebhookEndpoint:
        """Replace selected mutable endpoint fields atomically."""

        with self._lock:
            existing = self.get_endpoint(endpoint_id)
            if url is not None:
                validate_webhook_url(url, allow_private_networks=self.allow_private_networks)
            patterns = existing.event_patterns
            if event_patterns is not None:
                if isinstance(event_patterns, (str, bytes, bytearray)):
                    raise WebhookValidationError(
                        "event_patterns must be an iterable of strings",
                        field="event_patterns",
                        reason="invalid_patterns",
                    )
                patterns = tuple(validate_event_pattern(item) for item in event_patterns)
            updated = WebhookEndpoint(
                id=existing.id,
                tenant_id=existing.tenant_id,
                url=existing.url if url is None else url,
                event_patterns=patterns,
                secret_id=existing.secret_id,
                enabled=existing.enabled if enabled is None else enabled,
                created_at=existing.created_at,
                headers=existing.headers if headers is None else validate_headers(headers),
                timeout_seconds=(
                    existing.timeout_seconds
                    if timeout_seconds is None
                    else validate_timeout(timeout_seconds)
                ),
                max_attempts=(
                    existing.max_attempts
                    if max_attempts is None
                    else validate_max_attempts(max_attempts)
                ),
                previous_secret_id=existing.previous_secret_id,
                rotation_until=existing.rotation_until,
            )
            self._endpoints[endpoint_id] = updated
            return updated

    def enable_endpoint(self, endpoint_id: str) -> WebhookEndpoint:
        return self.update_endpoint(endpoint_id, enabled=True)

    def disable_endpoint(self, endpoint_id: str) -> WebhookEndpoint:
        return self.update_endpoint(endpoint_id, enabled=False)

    def delete_endpoint(self, endpoint_id: str) -> WebhookEndpoint:
        with self._lock:
            try:
                endpoint = self._endpoints.pop(endpoint_id)
            except KeyError:
                raise EndpointNotFoundError(endpoint_id) from None
            return endpoint

    def rotate_secret(
        self,
        endpoint_id: str,
        new_secret: str,
        *,
        new_secret_id: str | None = None,
        rotation_window_seconds: float | None = None,
        rotation_until: datetime | None = None,
    ) -> WebhookEndpoint:
        """Rotate an endpoint signing secret with a dual-signing window."""

        normalized_secret = validate_secret(new_secret, field_name="new_secret")
        now = self._clock()
        if rotation_window_seconds is not None and rotation_until is not None:
            raise WebhookValidationError(
                "Specify rotation_window_seconds or rotation_until, not both",
                field="rotation_until",
                reason="conflicting_arguments",
            )
        if rotation_window_seconds is not None:
            if (
                isinstance(rotation_window_seconds, bool)
                or not isinstance(rotation_window_seconds, (int, float))
                or rotation_window_seconds <= 0
            ):
                raise WebhookValidationError(
                    "rotation_window_seconds must be positive",
                    field="rotation_window_seconds",
                    reason="invalid_rotation_window",
                )
            until = now + timedelta(seconds=float(rotation_window_seconds))
        elif rotation_until is not None:
            until = ensure_utc(rotation_until, field_name="rotation_until")
            if until <= now:
                raise WebhookValidationError(
                    "rotation_until must be in the future",
                    field="rotation_until",
                    reason="invalid_rotation_window",
                )
        else:
            until = now + timedelta(seconds=DEFAULT_ROTATION_WINDOW_SECONDS)
        with self._lock:
            existing = self.get_endpoint(endpoint_id)
            old_secret = self._secret_get(existing.secret_id)
            if new_secret_id is not None:
                current_secret_id = validate_identifier(new_secret_id, field_name="new_secret_id")
                if current_secret_id == existing.secret_id:
                    previous_secret_id = f"whs_prev_{uuid.uuid4().hex}"
                    self._secret_set(previous_secret_id, old_secret)
                else:
                    previous_secret_id = existing.secret_id
                self._secret_set(current_secret_id, normalized_secret)
            else:
                current_secret_id = existing.secret_id
                previous_secret_id = f"whs_prev_{uuid.uuid4().hex}"
                self._secret_set(previous_secret_id, old_secret)
                self._secret_set(current_secret_id, normalized_secret)
            updated = WebhookEndpoint(
                id=existing.id,
                tenant_id=existing.tenant_id,
                url=existing.url,
                event_patterns=existing.event_patterns,
                secret_id=current_secret_id,
                enabled=existing.enabled,
                created_at=existing.created_at,
                headers=existing.headers,
                timeout_seconds=existing.timeout_seconds,
                max_attempts=existing.max_attempts,
                previous_secret_id=previous_secret_id,
                rotation_until=until,
            )
            self._endpoints[endpoint_id] = updated
            return updated

    def finish_secret_rotation(self, endpoint_id: str) -> WebhookEndpoint:
        with self._lock:
            existing = self.get_endpoint(endpoint_id)
            updated = WebhookEndpoint(
                id=existing.id,
                tenant_id=existing.tenant_id,
                url=existing.url,
                event_patterns=existing.event_patterns,
                secret_id=existing.secret_id,
                enabled=existing.enabled,
                created_at=existing.created_at,
                headers=existing.headers,
                timeout_seconds=existing.timeout_seconds,
                max_attempts=existing.max_attempts,
                previous_secret_id=None,
                rotation_until=None,
            )
            self._endpoints[endpoint_id] = updated
            return updated

    complete_secret_rotation = finish_secret_rotation
    end_secret_rotation = finish_secret_rotation

    def test_ping(
        self,
        endpoint_id: str,
        *,
        payload: Mapping[str, Any] | None = None,
        event_id: str | None = None,
        deliver: bool = False,
    ) -> DispatchResult:
        """Queue a ping event directly to one endpoint, bypassing filters."""

        endpoint = self.get_endpoint(endpoint_id)
        now = self._clock()
        ping_id = event_id if event_id is not None else f"ping_{uuid.uuid4().hex}"
        event_payload: dict[str, Any] = {
            "endpoint_id": endpoint.id,
            "message": "ping",
            "sent_at": now.isoformat(),
        }
        if payload is not None:
            if not isinstance(payload, Mapping):
                raise WebhookValidationError(
                    "ping payload must be a mapping",
                    field="payload",
                    reason="not_a_mapping",
                )
            event_payload.update(payload)
        event = WebhookEvent(
            id=ping_id,
            type="webhook.ping",
            tenant_id=endpoint.tenant_id,
            payload=event_payload,
            occurred_at=now,
            idempotency_key=f"ping:{endpoint.id}:{ping_id}",
        )
        delivery = self.dispatcher.enqueue_for_endpoint(event, endpoint)
        updated = delivery
        if deliver:
            self.dispatcher.deliver_due(now)
            updated = self.dispatcher.get_delivery(delivery.id) or delivery
        return DispatchResult(
            event=event,
            deliveries=(updated,),
            matched_endpoint_ids=(endpoint.id,),
        )

    ping_endpoint = test_ping
    send_test_ping = test_ping
    ping = test_ping

    def dispatch_event(self, event: WebhookEvent) -> DispatchResult:
        return self.dispatcher.dispatch_event(event)

    def deliver_due(self, now: datetime | None = None) -> tuple[Delivery, ...]:
        return self.dispatcher.deliver_due(now)

    def stats(self) -> Any:
        return self.dispatcher.stats()

    def export_state(self) -> dict[str, Any]:
        """Export JSON-compatible state containing secret IDs, never secrets."""

        with self._lock:
            endpoints = tuple(sorted(self._endpoints.values(), key=lambda item: item.id))
            secret_ids = sorted(self._secret_ids_referenced(endpoints))
        return build_state(
            endpoints=endpoints,
            events=self.store.list_events(),
            deliveries=self.store.list_deliveries(),
            secret_ids=secret_ids,
            retry_policy=self.dispatcher.retry_policy,
        )

    def export_state_json(self, *, indent: int | None = None) -> str:
        return json.dumps(
            self.export_state(),
            sort_keys=True,
            separators=(",", ":") if indent is None else None,
            indent=indent,
        )

    def import_state(
        self,
        state: Mapping[str, Any] | str | bytes | bytearray,
        *,
        replace: bool = True,
    ) -> None:
        """Validate and atomically import state produced by :meth:`export_state`."""

        if not isinstance(replace, bool):
            raise WebhookValidationError(
                "replace must be a boolean",
                field="replace",
                reason="invalid_boolean",
            )
        endpoints, events, deliveries, _secret_ids, retry_policy = parse_state(
            state,
            secret_getter=self._secret_get,
            allow_private_networks=self.allow_private_networks,
        )
        with self._lock:
            if replace:
                endpoint_map = {endpoint.id: endpoint for endpoint in endpoints}
                event_by_id = {event.id: event for event in events}
                delivery_ids = {delivery.id for delivery in deliveries}
                if len(endpoint_map) != len(endpoints):
                    raise WebhookStateError(
                        "Duplicate endpoint ID in webhook state",
                        reason="duplicate_endpoint",
                    )
                for delivery in deliveries:
                    if delivery.endpoint_id not in endpoint_map:
                        raise WebhookStateError(
                            "Delivery references an endpoint missing from import",
                            reason="unknown_endpoint_reference",
                        )
                    if delivery.event_id not in event_by_id:
                        raise WebhookStateError(
                            "Delivery references an event missing from import",
                            reason="unknown_event_reference",
                        )
                if len(delivery_ids) != len(deliveries):
                    raise WebhookStateError(
                        "Duplicate delivery ID in webhook state",
                        reason="duplicate_delivery",
                    )
                self.store.replace_contents(events, deliveries)
                self._endpoints = endpoint_map
            else:
                combined_endpoints = dict(self._endpoints)
                for endpoint in endpoints:
                    existing = combined_endpoints.get(endpoint.id)
                    if existing is not None:
                        if existing != endpoint:
                            raise WebhookStateError(
                                f"Endpoint {endpoint.id!r} conflicts with existing endpoint",
                                reason="duplicate_endpoint",
                                field="endpoints",
                            )
                        continue
                    combined_endpoints[endpoint.id] = endpoint
                self.store.merge_contents(events, deliveries)
                self._endpoints = combined_endpoints
            if retry_policy is not None:
                self.dispatcher.retry_policy = retry_policy
            self.dispatcher.reset_circuit()


__all__ = [
    "DEFAULT_ROTATION_WINDOW_SECONDS",
    "InMemorySecretStore",
    "STATE_FORMAT",
    "STATE_SCHEMA_VERSION",
    "WebhookService",
]
