"""Immutable models and request fingerprinting for API protection."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from .errors import IdempotencyValidationError

MAX_KEY_LENGTH = 255
MAX_SCOPE_LENGTH = 255
MAX_FINGERPRINT_LENGTH = 256
MAX_LEASE_LENGTH = 256
DEFAULT_IDLE_TIMEOUT_SECONDS = 300.0
DEFAULT_IDEMPOTENCY_TTL_SECONDS = 86_400.0


class IdempotencyState(StrEnum):
    """Outcome of beginning an idempotent write operation."""

    NEW = "new"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    """Decision returned by a token-bucket acquisition or peek operation.

    ``reset_at`` uses the same clock domain as the limiter's clock and denotes
    when the bucket would next be full.
    """

    allowed: bool
    remaining: float
    retry_after_seconds: float
    reset_at: float


@dataclass(frozen=True, slots=True)
class IdempotencyResult:
    """State-machine result returned by :class:`IdempotencyStore`."""

    state: IdempotencyState
    lease: str | None = None
    status: int | None = None
    body: Any = None
    expires_at: datetime | None = None
    retry_after_seconds: float | None = None

    @property
    def response_status(self) -> int | None:
        """Alias for the stored HTTP response status."""

        return self.status

    @property
    def response_body(self) -> Any:
        """Alias for the stored response body."""

        return self.body


def _validate_json_keys(value: Any, *, active: set[int]) -> None:
    if isinstance(value, Mapping):
        value_id = id(value)
        if value_id in active:
            raise IdempotencyValidationError(
                "body must not contain circular references",
                details={"field": "body", "reason": "circular_reference"},
            )
        active.add(value_id)
        try:
            for key, nested in value.items():
                if not isinstance(key, str):
                    raise IdempotencyValidationError(
                        "JSON object keys must be strings",
                        details={
                            "field": "body",
                            "key_type": type(key).__name__,
                        },
                    )
                _validate_json_keys(nested, active=active)
        finally:
            active.remove(value_id)
    elif isinstance(value, (list, tuple)):
        value_id = id(value)
        if value_id in active:
            raise IdempotencyValidationError(
                "body must not contain circular references",
                details={"field": "body", "reason": "circular_reference"},
            )
        active.add(value_id)
        try:
            for item in value:
                _validate_json_keys(item, active=active)
        finally:
            active.remove(value_id)


def compute_request_fingerprint(method: str, path: str, body: Any = None) -> str:
    """Return a stable SHA-256 fingerprint for a write request.

    The method is case-normalized, nested JSON object keys are sorted, and
    insignificant JSON whitespace is removed before hashing. Non-string JSON
    object keys, non-finite numbers, and non-serializable values are rejected.
    """

    if not isinstance(method, str) or not method.strip():
        raise IdempotencyValidationError(
            "method must be a non-empty string",
            details={
                "field": "method",
                "value_type": type(method).__name__,
            },
        )
    if not isinstance(path, str) or not path.strip():
        raise IdempotencyValidationError(
            "path must be a non-empty string",
            details={
                "field": "path",
                "value_type": type(path).__name__,
            },
        )

    normalized_method = method.strip().upper()
    _validate_json_keys(body, active=set())
    try:
        payload = json.dumps(
            {
                "method": normalized_method,
                "path": path,
                "body": body,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise IdempotencyValidationError(
            "body must be JSON-serializable with finite numbers and string keys",
            details={
                "field": "body",
                "value_type": type(body).__name__,
            },
        ) from exc
    return hashlib.sha256(payload).hexdigest()
