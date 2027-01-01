"""Thread-safe in-memory webhook event and delivery storage."""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ._validation import ensure_utc
from .errors import WebhookValidationError
from .models import Delivery, DeliveryStatus, WebhookEvent


@dataclass(frozen=True, slots=True)
class EndpointStats:
    """Per-endpoint delivery counters and last outcome timestamps."""

    endpoint_id: str
    total: int = 0
    pending: int = 0
    delivered: int = 0
    failed: int = 0
    dead: int = 0
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "endpoint_id": self.endpoint_id,
            "total": self.total,
            "pending": self.pending,
            "delivered": self.delivered,
            "failed": self.failed,
            "dead": self.dead,
            "last_success_at": (
                None if self.last_success_at is None else self.last_success_at.isoformat()
            ),
            "last_failure_at": (
                None if self.last_failure_at is None else self.last_failure_at.isoformat()
            ),
        }


@dataclass(frozen=True, slots=True)
class WebhookStats:
    """Aggregate dispatcher statistics."""

    total: int = 0
    pending: int = 0
    delivered: int = 0
    failed: int = 0
    dead: int = 0
    success_rate: float = 0.0
    endpoints: Mapping[str, EndpointStats] = field(default_factory=dict)

    @property
    def counts(self) -> dict[str, int]:
        return {
            "pending": self.pending,
            "delivered": self.delivered,
            "failed": self.failed,
            "dead": self.dead,
            "total": self.total,
        }

    @property
    def by_status(self) -> dict[str, int]:
        return {
            "pending": self.pending,
            "delivered": self.delivered,
            "failed": self.failed,
            "dead": self.dead,
        }

    @property
    def per_endpoint(self) -> Mapping[str, EndpointStats]:
        return self.endpoints

    def to_dict(self) -> dict[str, Any]:
        return {
            "counts": self.counts,
            "total": self.total,
            "pending": self.pending,
            "delivered": self.delivered,
            "failed": self.failed,
            "dead": self.dead,
            "success_rate": self.success_rate,
            "endpoints": {
                endpoint_id: stats.to_dict()
                for endpoint_id, stats in sorted(self.endpoints.items())
            },
            "per_endpoint": {
                endpoint_id: stats.to_dict()
                for endpoint_id, stats in sorted(self.endpoints.items())
            },
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]


class InMemoryDeliveryStore:
    """Thread-safe in-memory store for webhook events and deliveries."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._events: dict[str, WebhookEvent] = {}
        self._deliveries: dict[str, Delivery] = {}
        self._order: list[str] = []

    def __len__(self) -> int:
        with self._lock:
            return len(self._deliveries)

    def add_event(self, event: WebhookEvent) -> WebhookEvent:
        if not isinstance(event, WebhookEvent):
            raise WebhookValidationError(
                "event must be a WebhookEvent",
                field="event",
                reason="invalid_type",
            )
        with self._lock:
            existing = self._events.get(event.id)
            if existing is not None and existing != event:
                raise WebhookValidationError(
                    f"Event {event.id!r} already exists with different content",
                    field="event_id",
                    reason="duplicate_event",
                )
            self._events[event.id] = event
            return event

    def get_event(self, event_id: str) -> WebhookEvent | None:
        with self._lock:
            return self._events.get(event_id)

    def list_events(self) -> tuple[WebhookEvent, ...]:
        with self._lock:
            return tuple(sorted(self._events.values(), key=lambda item: (item.occurred_at, item.id)))

    def add_delivery(self, delivery: Delivery) -> Delivery:
        if not isinstance(delivery, Delivery):
            raise WebhookValidationError(
                "delivery must be a Delivery",
                field="delivery",
                reason="invalid_type",
            )
        with self._lock:
            if delivery.id in self._deliveries:
                raise WebhookValidationError(
                    f"Delivery {delivery.id!r} already exists",
                    field="delivery_id",
                    reason="duplicate_delivery",
                )
            self._deliveries[delivery.id] = delivery
            self._order.append(delivery.id)
            return delivery

    def get_delivery(self, delivery_id: str) -> Delivery | None:
        with self._lock:
            return self._deliveries.get(delivery_id)

    def update_delivery(self, delivery: Delivery) -> Delivery:
        if not isinstance(delivery, Delivery):
            raise WebhookValidationError(
                "delivery must be a Delivery",
                field="delivery",
                reason="invalid_type",
            )
        with self._lock:
            if delivery.id not in self._deliveries:
                raise WebhookValidationError(
                    f"Delivery {delivery.id!r} does not exist",
                    field="delivery_id",
                    reason="missing_delivery",
                )
            self._deliveries[delivery.id] = delivery
            return delivery

    def list_deliveries(
        self,
        *,
        endpoint_id: str | None = None,
        event_id: str | None = None,
        status: DeliveryStatus | str | None = None,
    ) -> tuple[Delivery, ...]:
        normalized_status: DeliveryStatus | None = None
        if status is not None:
            try:
                normalized_status = DeliveryStatus(status)
            except ValueError:
                raise WebhookValidationError(
                    f"unknown delivery status {status!r}",
                    field="status",
                    reason="invalid_status",
                ) from None
        with self._lock:
            result: list[Delivery] = []
            for delivery_id in self._order:
                delivery = self._deliveries.get(delivery_id)
                if delivery is None:
                    continue
                if endpoint_id is not None and delivery.endpoint_id != endpoint_id:
                    continue
                if event_id is not None and delivery.event_id != event_id:
                    continue
                if normalized_status is not None and delivery.status != normalized_status:
                    continue
                result.append(delivery)
            return tuple(result)

    def due_deliveries(self, now: datetime) -> tuple[Delivery, ...]:
        current = ensure_utc(now, field_name="now")
        with self._lock:
            due = [
                delivery
                for delivery in self._deliveries.values()
                if delivery.status == DeliveryStatus.PENDING
                and (delivery.next_attempt_at is None or delivery.next_attempt_at <= current)
            ]
            due.sort(
                key=lambda item: (
                    item.next_attempt_at or item.created_at,
                    item.created_at,
                )
            )
            return tuple(due)

    def replace_contents(
        self,
        events: Iterable[WebhookEvent],
        deliveries: Iterable[Delivery],
    ) -> None:
        event_map = {event.id: event for event in events}
        delivery_list = list(deliveries)
        delivery_map = {delivery.id: delivery for delivery in delivery_list}
        with self._lock:
            self._events = event_map
            self._deliveries = delivery_map
            self._order = [delivery.id for delivery in delivery_list]

    def merge_contents(
        self,
        events: Iterable[WebhookEvent],
        deliveries: Iterable[Delivery],
    ) -> None:
        event_list = list(events)
        delivery_list = list(deliveries)
        with self._lock:
            new_events: dict[str, WebhookEvent] = {}
            seen_event_ids: set[str] = set()
            for event in event_list:
                if event.id in seen_event_ids:
                    raise WebhookValidationError(
                        f"Duplicate event {event.id!r} in import",
                        field="event_id",
                        reason="duplicate_event",
                    )
                seen_event_ids.add(event.id)
                existing = self._events.get(event.id)
                if existing is not None and existing != event:
                    raise WebhookValidationError(
                        f"Event {event.id!r} conflicts with existing event",
                        field="event_id",
                        reason="duplicate_event",
                    )
                if existing is None:
                    new_events[event.id] = event
            new_deliveries: dict[str, Delivery] = {}
            seen_delivery_ids: set[str] = set()
            for delivery in delivery_list:
                if delivery.id in seen_delivery_ids:
                    raise WebhookValidationError(
                        f"Duplicate delivery {delivery.id!r} in import",
                        field="delivery_id",
                        reason="duplicate_delivery",
                    )
                seen_delivery_ids.add(delivery.id)
                existing_delivery = self._deliveries.get(delivery.id)
                if existing_delivery is not None and existing_delivery != delivery:
                    raise WebhookValidationError(
                        f"Delivery {delivery.id!r} conflicts with existing delivery",
                        field="delivery_id",
                        reason="duplicate_delivery",
                    )
                if existing_delivery is None:
                    if delivery.id in new_deliveries:
                        raise WebhookValidationError(
                            f"Duplicate delivery {delivery.id!r} in import",
                            field="delivery_id",
                            reason="duplicate_delivery",
                        )
                    new_deliveries[delivery.id] = delivery
            self._events.update(new_events)
            for delivery in delivery_list:
                if delivery.id in new_deliveries and delivery.id not in self._deliveries:
                    self._deliveries[delivery.id] = new_deliveries[delivery.id]
                    self._order.append(delivery.id)


__all__ = ["EndpointStats", "InMemoryDeliveryStore", "WebhookStats"]
