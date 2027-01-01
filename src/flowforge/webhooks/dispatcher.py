"""Thread-safe outbound webhook dispatcher with retries and circuit breaking."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol, runtime_checkable

from ._validation import (
    MAX_RESPONSE_EXCERPT_LENGTH,
    ClockLike,
    ensure_utc,
    resolve_clock,
    truncate_text,
    validate_bool,
    validate_webhook_url,
)
from .breaker import CircuitBreaker
from .errors import (
    CircuitOpenError,
    DeliveryError,
    EndpointNotFoundError,
    InvalidWebhookUrlError,
    SecretNotFoundError,
    WebhookValidationError,
)
from .models import (
    CircuitState,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    WebhookEndpoint,
    WebhookEvent,
    WebhookRequest,
    WebhookResponse,
    event_matches,
)
from .retry import RetryPolicy, is_retryable_status
from .signing import SIGNATURE_HEADER, sign
from .store import EndpointStats, InMemoryDeliveryStore, WebhookStats


@runtime_checkable
class Transport(Protocol):
    """Object exposing ``send(request)`` for webhook delivery."""

    def send(self, request: WebhookRequest) -> Any:
        ...


@dataclass(frozen=True, slots=True)
class DispatchResult:
    """Result of fanning one event out to matching endpoints."""

    event: WebhookEvent
    deliveries: tuple[Delivery, ...]
    matched_endpoint_ids: tuple[str, ...] = ()


class WebhookDispatcher:
    """Fan out events to endpoints and deliver due webhook requests."""

    def __init__(
        self,
        *,
        transport: Transport,
        clock: ClockLike | None = None,
        retry_policy: RetryPolicy | None = None,
        rng: Any = None,
        failure_threshold: int = 5,
        circuit_open_seconds: float = 60.0,
        allow_private_networks: bool = False,
        response_excerpt_length: int = MAX_RESPONSE_EXCERPT_LENGTH,
        secret_resolver: Callable[[str], str] | None = None,
        secret_store: Mapping[str, str] | None = None,
        store: InMemoryDeliveryStore | None = None,
    ) -> None:
        if not callable(transport) and not callable(getattr(transport, "send", None)):
            raise WebhookValidationError(
                "transport must be callable",
                field="transport",
                reason="invalid_transport",
            )
        if (
            isinstance(response_excerpt_length, bool)
            or not isinstance(response_excerpt_length, int)
            or response_excerpt_length < 0
        ):
            raise WebhookValidationError(
                "response_excerpt_length must be a non-negative integer",
                field="response_excerpt_length",
                reason="invalid_config",
            )
        if store is not None and not isinstance(store, InMemoryDeliveryStore):
            raise WebhookValidationError(
                "store must be an InMemoryDeliveryStore",
                field="store",
                reason="invalid_store",
            )
        if secret_resolver is not None and not callable(secret_resolver):
            raise WebhookValidationError(
                "secret_resolver must be callable",
                field="secret_resolver",
                reason="invalid_secret_resolver",
            )
        if secret_store is not None and not isinstance(secret_store, Mapping):
            raise WebhookValidationError(
                "secret_store must be a mapping",
                field="secret_store",
                reason="invalid_secret_store",
            )
        self._transport = transport
        self._now = resolve_clock(clock)
        if retry_policy is None:
            retry_policy = RetryPolicy()
        if not isinstance(retry_policy, RetryPolicy):
            raise WebhookValidationError(
                "retry_policy must be a RetryPolicy",
                field="retry_policy",
                reason="invalid_retry_policy",
            )
        self.retry_policy = retry_policy
        self._rng = rng
        self._breaker = CircuitBreaker(
            failure_threshold=failure_threshold,
            open_seconds=circuit_open_seconds,
        )
        self.failure_threshold = failure_threshold
        self.circuit_open_seconds = float(circuit_open_seconds)
        self.allow_private_networks = bool(allow_private_networks)
        self.response_excerpt_length = response_excerpt_length
        self._secret_resolver = secret_resolver
        self._secret_map: dict[str, str] = dict(secret_store or {})
        self._lock = threading.RLock()
        self._store = store if store is not None else InMemoryDeliveryStore()
        self._in_flight: set[str] = set()
        self._endpoint_source: Iterable[WebhookEndpoint] | Callable[[], Iterable[WebhookEndpoint]] | None = None
        self._id_factory: Callable[[], str] = lambda: f"del_{uuid.uuid4().hex}"

    @property
    def store(self) -> InMemoryDeliveryStore:
        return self._store

    def now(self) -> datetime:
        return self._now()

    def set_secret(self, secret_id: str, secret: str) -> None:
        if not isinstance(secret_id, str) or not secret_id:
            raise WebhookValidationError(
                "secret_id must be a non-empty string",
                field="secret_id",
                reason="invalid_secret_id",
            )
        if not isinstance(secret, str) or not secret:
            raise WebhookValidationError(
                "secret must be a non-empty string",
                field="secret",
                reason="invalid_secret",
            )
        self._secret_map[secret_id] = secret

    def set_secret_resolver(self, resolver: Callable[[str], str] | None) -> None:
        if resolver is not None and not callable(resolver):
            raise WebhookValidationError(
                "secret_resolver must be callable",
                field="secret_resolver",
                reason="invalid_secret_resolver",
            )
        self._secret_resolver = resolver

    def _resolve_secret(self, secret_id: str) -> str:
        if self._secret_resolver is not None:
            try:
                secret = self._secret_resolver(secret_id)
            except SecretNotFoundError:
                raise
            except Exception as exc:
                raise SecretNotFoundError(secret_id) from exc
        else:
            try:
                secret = self._secret_map[secret_id]
            except KeyError:
                raise SecretNotFoundError(secret_id) from None
        if not isinstance(secret, str) or not secret:
            raise SecretNotFoundError(secret_id)
        return secret

    register_endpoint_secret = set_secret

    def set_endpoint_source(
        self,
        endpoints: Iterable[WebhookEndpoint] | Callable[[], Iterable[WebhookEndpoint]],
    ) -> None:
        if endpoints is not None and not callable(endpoints) and not hasattr(endpoints, "__iter__"):
            raise WebhookValidationError(
                "endpoints must be an iterable or callable",
                field="endpoints",
                reason="invalid_endpoints",
            )
        self._endpoint_source = endpoints

    def _resolve_endpoints(self) -> Iterable[WebhookEndpoint]:
        source = self._endpoint_source
        if source is None:
            raise WebhookValidationError(
                "dispatcher has no endpoint source",
                field="endpoints",
                reason="missing_endpoint_source",
            )
        return source() if callable(source) else source

    def dispatch_event(self, event: WebhookEvent) -> DispatchResult:
        """Fan out *event* to matching enabled endpoints from the endpoint source."""

        return self.dispatch_event_to_endpoints(event, self._resolve_endpoints())

    def dispatch_event_to_endpoints(
        self,
        event: WebhookEvent,
        endpoints: Iterable[WebhookEndpoint],
    ) -> DispatchResult:
        """Queue one pending delivery per matching enabled endpoint."""

        if not isinstance(event, WebhookEvent):
            raise WebhookValidationError(
                "event must be a WebhookEvent",
                field="event",
                reason="invalid_type",
            )
        if isinstance(endpoints, (str, bytes, bytearray)) or not hasattr(endpoints, "__iter__"):
            raise WebhookValidationError(
                "endpoints must be an iterable of WebhookEndpoint",
                field="endpoints",
                reason="invalid_endpoints",
            )
        now = self._now()
        queued: list[Delivery] = []
        matched: list[str] = []
        with self._lock:
            self._store.add_event(event)
            for endpoint in endpoints:
                if not isinstance(endpoint, WebhookEndpoint):
                    raise WebhookValidationError(
                        "endpoints must contain WebhookEndpoint instances",
                        field="endpoints",
                        reason="invalid_endpoints",
                    )
                validate_webhook_url(
                    endpoint.url,
                    allow_private_networks=self.allow_private_networks,
                )
                if not endpoint.enabled or endpoint.tenant_id != event.tenant_id:
                    continue
                if not event_matches(endpoint.event_patterns, event.type):
                    continue
                next_attempt = now
                open_until = self._breaker.open_until(endpoint.id)
                if open_until is not None and open_until > now:
                    next_attempt = open_until
                delivery = Delivery(
                    id=self._id_factory(),
                    endpoint_id=endpoint.id,
                    event_id=event.id,
                    status=DeliveryStatus.PENDING,
                    attempts=(),
                    next_attempt_at=next_attempt,
                    created_at=now,
                )
                self._store.add_delivery(delivery)
                queued.append(delivery)
                matched.append(endpoint.id)
            return DispatchResult(
                event=event,
                deliveries=tuple(queued),
                matched_endpoint_ids=tuple(matched),
            )

    def enqueue_for_endpoint(
        self,
        event: WebhookEvent,
        endpoint: WebhookEndpoint,
        *,
        next_attempt_at: datetime | None = None,
    ) -> Delivery:
        """Force-queue a delivery to one endpoint regardless of subscriptions."""

        if not isinstance(event, WebhookEvent) or not isinstance(endpoint, WebhookEndpoint):
            raise WebhookValidationError(
                "event and endpoint must be webhook models",
                field="delivery",
                reason="invalid_type",
            )
        validate_webhook_url(endpoint.url, allow_private_networks=self.allow_private_networks)
        now = self._now()
        attempt_at = (
            now
            if next_attempt_at is None
            else ensure_utc(next_attempt_at, field_name="next_attempt_at")
        )
        with self._lock:
            self._store.add_event(event)
            delivery = Delivery(
                id=self._id_factory(),
                endpoint_id=endpoint.id,
                event_id=event.id,
                status=DeliveryStatus.PENDING,
                attempts=(),
                next_attempt_at=attempt_at,
                created_at=now,
            )
            self._store.add_delivery(delivery)
            return delivery

    def circuit_state(self, endpoint_id: str, *, now: datetime | None = None) -> CircuitState:
        current = self._now() if now is None else ensure_utc(now, field_name="now")
        return self._breaker.state(endpoint_id, now=current)

    def circuit_open_until(self, endpoint_id: str) -> datetime | None:
        return self._breaker.open_until(endpoint_id)

    def reset_circuit(self, endpoint_id: str | None = None) -> None:
        self._breaker.reset(endpoint_id)

    def pending_deliveries(self) -> tuple[Delivery, ...]:
        return self._store.list_deliveries(status=DeliveryStatus.PENDING)

    def deliveries_for_endpoint(self, endpoint_id: str) -> tuple[Delivery, ...]:
        return self._store.list_deliveries(endpoint_id=endpoint_id)

    def deliveries_for_event(self, event_id: str) -> tuple[Delivery, ...]:
        return self._store.list_deliveries(event_id=event_id)

    def deliveries_by_status(self, status: DeliveryStatus | str) -> tuple[Delivery, ...]:
        return self._store.list_deliveries(status=status)

    def list_deliveries(
        self,
        *,
        endpoint_id: str | None = None,
        event_id: str | None = None,
        status: DeliveryStatus | str | None = None,
    ) -> tuple[Delivery, ...]:
        return self._store.list_deliveries(
            endpoint_id=endpoint_id,
            event_id=event_id,
            status=status,
        )

    def get_delivery(self, delivery_id: str) -> Delivery | None:
        return self._store.get_delivery(delivery_id)

    def _find_endpoint(self, endpoint_id: str) -> WebhookEndpoint:
        source = self._endpoint_source
        if source is None:
            raise EndpointNotFoundError(endpoint_id)
        endpoints = source() if callable(source) else source
        for endpoint in endpoints:
            if isinstance(endpoint, WebhookEndpoint) and endpoint.id == endpoint_id:
                return endpoint
        raise EndpointNotFoundError(endpoint_id)

    def _build_request(
        self,
        endpoint: WebhookEndpoint,
        event: WebhookEvent,
        delivery: Delivery,
        attempt_number: int,
        started_at: datetime,
    ) -> WebhookRequest:
        body = event.to_canonical_body()
        current_secret = self._resolve_secret(endpoint.secret_id)
        timestamp = int(started_at.timestamp())
        previous_secret: str | None = None
        if endpoint.previous_secret_id is not None and (
            endpoint.rotation_until is None or started_at <= endpoint.rotation_until
        ):
            try:
                previous_secret = self._resolve_secret(endpoint.previous_secret_id)
            except SecretNotFoundError:
                previous_secret = None
        signature_header = sign(
            body,
            current_secret,
            timestamp=timestamp,
            previous_secret=previous_secret,
        )
        headers: dict[str, str] = dict(endpoint.headers)
        headers.update(
            {
                "Content-Type": "application/json",
                "User-Agent": "FlowForge-Webhook/0.9",
                "X-FlowForge-Event": event.type,
                "X-FlowForge-Event-Id": event.id,
                "X-FlowForge-Delivery": delivery.id,
                "X-FlowForge-Attempt": str(attempt_number),
                "X-FlowForge-Timestamp": str(timestamp),
                SIGNATURE_HEADER: signature_header,
                "Idempotency-Key": event.idempotency_key or event.id,
            }
        )
        return WebhookRequest(
            url=endpoint.url,
            headers=headers,
            body=body,
            timeout_seconds=endpoint.timeout_seconds,
            endpoint_id=endpoint.id,
            event_id=event.id,
            delivery_id=delivery.id,
            attempt_number=attempt_number,
        )

    def _execute_transport(self, request: WebhookRequest) -> WebhookResponse:
        try:
            raw = self._transport(request) if callable(self._transport) else self._transport.send(request)  # type: ignore[attr-defined]
        except DeliveryError:
            raise
        except Exception as exc:
            raise DeliveryError(
                f"Transport failed: {type(exc).__name__}: {exc}",
                endpoint_id=request.endpoint_id,
                retryable=True,
                reason="transport_exception",
            ) from exc
        if isinstance(raw, WebhookResponse):
            return raw
        if isinstance(raw, Mapping):
            status = raw.get("status_code", raw.get("status"))
            headers = raw.get("headers", {})
            body = raw.get("body", b"")
        else:
            status = getattr(raw, "status_code", getattr(raw, "status", None))
            headers = getattr(raw, "headers", {})
            body = getattr(raw, "body", b"")
        try:
            return WebhookResponse(status_code=status, headers=headers, body=body)  # type: ignore[arg-type]
        except WebhookValidationError as exc:
            raise DeliveryError(
                f"Transport returned an invalid response: {exc.message}",
                endpoint_id=request.endpoint_id,
                retryable=True,
                reason="invalid_transport_response",
            ) from exc

    def _deliver_one(self, delivery: Delivery, current: datetime) -> Delivery:
        endpoint = self._find_endpoint(delivery.endpoint_id)
        event = self._store.get_event(delivery.event_id)
        if event is None:
            raise WebhookValidationError(
                f"Event {delivery.event_id!r} was not found for delivery {delivery.id!r}",
                field="event_id",
                reason="missing_event",
            )
        validate_webhook_url(endpoint.url, allow_private_networks=self.allow_private_networks)
        attempt_number = len(delivery.attempts) + 1
        started_at = current
        status_code: int | None = None
        error: str | None = None
        excerpt = ""
        response: WebhookResponse | None = None
        retryable = False
        missing_secret = False
        circuit_acquired = False
        circuit_deferred = False
        try:
            self._breaker.acquire(endpoint.id, now=current)
            circuit_acquired = True
            request = self._build_request(endpoint, event, delivery, attempt_number, started_at)
            response = self._execute_transport(request)
            status_code = response.status_code
            excerpt = truncate_text(response.body, self.response_excerpt_length)
            if 200 <= status_code < 300:
                error = None
                retryable = False
            else:
                error = f"HTTP {status_code}"
                retryable = is_retryable_status(status_code, self.retry_policy)
        except CircuitOpenError as exc:
            circuit_deferred = True
            error = exc.message
            retryable = True
            status_code = None
        except SecretNotFoundError as exc:
            error = exc.message
            retryable = False
            missing_secret = True
        except InvalidWebhookUrlError:
            raise
        except DeliveryError as exc:
            status_code = exc.status_code
            error = exc.message
            retryable = bool(exc.retryable)
        except WebhookValidationError as exc:
            error = exc.message
            retryable = False
        except Exception as exc:
            error = f"Unexpected delivery failure: {type(exc).__name__}: {exc}"
            retryable = True
        finally:
            if circuit_acquired:
                self._breaker.release_probe(endpoint.id)

        if missing_secret:
            return Delivery(
                id=delivery.id,
                endpoint_id=delivery.endpoint_id,
                event_id=delivery.event_id,
                status=DeliveryStatus.FAILED,
                attempts=delivery.attempts,
                next_attempt_at=None,
                created_at=delivery.created_at,
            )

        finished_at = self._now()
        if finished_at < started_at:
            finished_at = started_at
        if circuit_deferred:
            return Delivery(
                id=delivery.id,
                endpoint_id=delivery.endpoint_id,
                event_id=delivery.event_id,
                status=DeliveryStatus.PENDING,
                attempts=delivery.attempts,
                next_attempt_at=self.circuit_open_until(endpoint.id) or current,
                created_at=delivery.created_at,
            )

        attempt = DeliveryAttempt(
            number=attempt_number,
            started_at=started_at,
            finished_at=finished_at,
            status_code=status_code,
            error=error,
            response_excerpt=excerpt,
        )
        attempts = delivery.attempts + (attempt,)
        if status_code is not None and 200 <= status_code < 300:
            self._breaker.record_success(endpoint.id)
            return Delivery(
                id=delivery.id,
                endpoint_id=delivery.endpoint_id,
                event_id=delivery.event_id,
                status=DeliveryStatus.DELIVERED,
                attempts=attempts,
                next_attempt_at=None,
                created_at=delivery.created_at,
            )

        if retryable:
            self._breaker.record_failure(endpoint.id, now=finished_at)
        if not retryable or attempt_number >= endpoint.max_attempts:
            return Delivery(
                id=delivery.id,
                endpoint_id=delivery.endpoint_id,
                event_id=delivery.event_id,
                status=DeliveryStatus.DEAD if retryable else DeliveryStatus.FAILED,
                attempts=attempts,
                next_attempt_at=None,
                created_at=delivery.created_at,
            )

        retry_after = response.header("Retry-After") if response is not None else None
        delay = self.retry_policy.next_delay(
            attempt_number,
            rng=self._rng,
            retry_after=retry_after,
            now=current,
        )
        next_attempt = current + timedelta(seconds=delay)
        open_until = self.circuit_open_until(endpoint.id)
        if open_until is not None and next_attempt < open_until:
            next_attempt = open_until
        return Delivery(
            id=delivery.id,
            endpoint_id=delivery.endpoint_id,
            event_id=delivery.event_id,
            status=DeliveryStatus.PENDING,
            attempts=attempts,
            next_attempt_at=next_attempt,
            created_at=delivery.created_at,
        )

    def deliver_due(self, now: datetime | None = None) -> tuple[Delivery, ...]:
        """Process pending deliveries whose next attempt is due at *now*."""

        current = self._now() if now is None else ensure_utc(now, field_name="now")
        with self._lock:
            candidates = [
                delivery
                for delivery in self._store.due_deliveries(current)
                if delivery.id not in self._in_flight
            ]
            for delivery in candidates:
                self._in_flight.add(delivery.id)
        processed: list[Delivery] = []
        try:
            for candidate in candidates:
                latest = self._store.get_delivery(candidate.id)
                if latest is None or latest.status != DeliveryStatus.PENDING:
                    continue
                try:
                    updated = self._deliver_one(latest, current)
                except Exception:
                    updated = Delivery(
                        id=latest.id,
                        endpoint_id=latest.endpoint_id,
                        event_id=latest.event_id,
                        status=DeliveryStatus.FAILED,
                        attempts=latest.attempts,
                        next_attempt_at=None,
                        created_at=latest.created_at,
                    )
                self._store.update_delivery(updated)
                processed.append(updated)
        finally:
            with self._lock:
                for candidate in candidates:
                    self._in_flight.discard(candidate.id)
        return tuple(processed)

    def stats(self) -> WebhookStats:
        """Return aggregate and per-endpoint delivery statistics."""

        deliveries = self._store.list_deliveries()
        counts = {
            DeliveryStatus.PENDING: 0,
            DeliveryStatus.DELIVERED: 0,
            DeliveryStatus.FAILED: 0,
            DeliveryStatus.DEAD: 0,
        }
        endpoint_data: dict[str, dict[str, Any]] = {}
        for delivery in deliveries:
            counts[delivery.status] = counts.get(delivery.status, 0) + 1
            data = endpoint_data.setdefault(
                delivery.endpoint_id,
                {
                    "total": 0,
                    "pending": 0,
                    "delivered": 0,
                    "failed": 0,
                    "dead": 0,
                    "last_success_at": None,
                    "last_failure_at": None,
                },
            )
            data["total"] += 1
            data[delivery.status.value] += 1
            for attempt in delivery.attempts:
                if attempt.succeeded:
                    if data["last_success_at"] is None or attempt.finished_at > data["last_success_at"]:
                        data["last_success_at"] = attempt.finished_at
                elif attempt.error is not None or attempt.status_code is not None:
                    if data["last_failure_at"] is None or attempt.finished_at > data["last_failure_at"]:
                        data["last_failure_at"] = attempt.finished_at
        terminal = (
            counts[DeliveryStatus.DELIVERED]
            + counts[DeliveryStatus.FAILED]
            + counts[DeliveryStatus.DEAD]
        )
        endpoints = {
            endpoint_id: EndpointStats(endpoint_id=endpoint_id, **data)
            for endpoint_id, data in sorted(endpoint_data.items())
        }
        return WebhookStats(
            total=len(deliveries),
            pending=counts[DeliveryStatus.PENDING],
            delivered=counts[DeliveryStatus.DELIVERED],
            failed=counts[DeliveryStatus.FAILED],
            dead=counts[DeliveryStatus.DEAD],
            success_rate=(counts[DeliveryStatus.DELIVERED] / terminal) if terminal else 0.0,
            endpoints=endpoints,
        )


__all__ = [
    "DispatchResult",
    "EndpointStats",
    "InMemoryDeliveryStore",
    "Transport",
    "WebhookDispatcher",
    "WebhookStats",
]
