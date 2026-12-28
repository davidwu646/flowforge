"""Structured errors raised by FlowForge usage metering and quotas."""

from __future__ import annotations

from ..domain.errors import FlowForgeError, ValidationError


class MeteringError(FlowForgeError):
    """Base class for usage metering, quota, and storage failures."""

    code = "METERING_ERROR"


class MeteringValidationError(ValidationError, MeteringError):
    """Raised when metering inputs, filters, quotas, or clocks are invalid."""

    code = "METERING_VALIDATION_ERROR"


class QuotaExceededError(MeteringError):
    """Raised when recording an event would exceed a hard quota.

    The error intentionally carries only non-sensitive quota accounting data;
    principal identifiers, API keys, request IDs, and payloads are omitted.
    """

    code = "QUOTA_EXCEEDED"

    def __init__(
        self,
        *,
        quota_id: str,
        metric: str,
        window: str,
        limit: int,
        current: int,
        requested: int,
        projected: int,
    ) -> None:
        self.quota_id = quota_id
        self.metric = metric
        self.window = window
        self.limit = limit
        self.current = current
        self.requested = requested
        self.projected = projected
        super().__init__(
            f"Usage quota {quota_id!r} exceeded for {metric} ({window} window)",
            details={
                "quota_id": quota_id,
                "metric": metric,
                "window": window,
                "limit": limit,
                "current": current,
                "requested": requested,
                "projected": projected,
            },
        )


class MeteringStoreError(MeteringError):
    """Raised when an injected metering store fails unexpectedly."""

    code = "METERING_STORE_ERROR"

    def __init__(self, operation: str) -> None:
        self.operation = operation
        super().__init__(
            f"Metering store operation {operation!r} failed",
            details={"operation": operation},
        )


class UsageEventConflictError(MeteringError):
    """Raised when an existing event_id is reused with different event data."""

    code = "USAGE_EVENT_CONFLICT"

    def __init__(self, event_id: str) -> None:
        self.event_id = event_id
        super().__init__(
            f"Usage event {event_id!r} already exists with different data",
            details={"event_id": event_id},
        )
