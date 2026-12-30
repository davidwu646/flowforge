"""Immutable distributed task envelopes and their validation helpers."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from typing import Any, Final

from .errors import EnvelopeValidationError

DEFAULT_SCHEMA_VERSION: Final[int] = 1
SUPPORTED_SCHEMA_VERSION: Final[int] = DEFAULT_SCHEMA_VERSION
MAX_IDENTIFIER_LENGTH: Final[int] = 255
MAX_PAYLOAD_BYTES: Final[int] = 1024 * 1024
MAX_HEADER_NAME_LENGTH: Final[int] = 128
MAX_HEADER_VALUE_LENGTH: Final[int] = 8192
MAX_HEADERS: Final[int] = 128
MAX_ATTEMPTS_LIMIT: Final[int] = 100
MAX_IDEMPOTENCY_KEY_LENGTH: Final[int] = 255
MAX_TRACE_ID_LENGTH: Final[int] = 128
MAX_SPAN_ID_LENGTH: Final[int] = 128

_HEADER_NAME_PATTERN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_IDEMPOTENCY_SEPARATOR = "\x00"


class Priority(IntEnum):
    """Task scheduling priority; higher values are scheduled first."""

    LOW = 0
    NORMAL = 1
    HIGH = 2
    CRITICAL = 3


def _validate_text(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise EnvelopeValidationError(
            f"{field_name} must be a string",
            field=field_name,
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    if not allow_empty and not value.strip():
        raise EnvelopeValidationError(
            f"{field_name} must be non-empty",
            field=field_name,
            reason="empty_value",
        )
    if len(value) > max_length:
        raise EnvelopeValidationError(
            f"{field_name} must not exceed {max_length} characters",
            field=field_name,
            reason="too_long",
            details={"length": len(value), "max_length": max_length},
        )
    if "\r" in value or "\n" in value:
        raise EnvelopeValidationError(
            f"{field_name} must be a single line",
            field=field_name,
            reason="control_character",
        )
    return value


def _validate_optional_text(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
) -> str | None:
    if value is None:
        return None
    return _validate_text(value, field_name=field_name, max_length=max_length)


def _normalize_timestamp(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise EnvelopeValidationError(
            f"{field_name} must be a timezone-aware datetime",
            field=field_name,
            reason="invalid_datetime",
            details={"value_type": type(value).__name__},
        )
    return value.astimezone(timezone.utc)


def _clone_json(value: object, *, path: str) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise EnvelopeValidationError(
                f"payload at {path} must contain only finite numbers",
                field="payload",
                reason="non_finite_number",
                details={"path": path},
            )
        return value
    if isinstance(value, Mapping):
        cloned: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise EnvelopeValidationError(
                    f"payload keys must be strings (at {path})",
                    field="payload",
                    reason="non_string_key",
                    details={"path": path, "key_type": type(key).__name__},
                )
            cloned[key] = _clone_json(nested, path=f"{path}.{key}")
        return cloned
    if isinstance(value, (list, tuple)):
        return [
            _clone_json(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    raise EnvelopeValidationError(
        f"payload at {path} is not JSON-compatible: {type(value).__name__}",
        field="payload",
        reason="non_json_value",
        details={"path": path, "value_type": type(value).__name__},
    )


def _validate_payload(payload: object, *, max_payload_bytes: int) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise EnvelopeValidationError(
            "payload must be a mapping",
            field="payload",
            reason="invalid_type",
            details={"value_type": type(payload).__name__},
        )
    normalized = _clone_json(payload, path="payload")
    if not isinstance(normalized, dict):
        raise EnvelopeValidationError(
            "payload must be a mapping",
            field="payload",
            reason="invalid_type",
        )
    encoded = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > max_payload_bytes:
        raise EnvelopeValidationError(
            f"payload exceeds {max_payload_bytes} bytes",
            field="payload",
            reason="payload_too_large",
            details={"size": len(encoded), "limit": max_payload_bytes},
        )
    return normalized


def _validate_headers(headers: object) -> dict[str, str]:
    if not isinstance(headers, Mapping):
        raise EnvelopeValidationError(
            "headers must be a mapping",
            field="headers",
            reason="invalid_type",
            details={"value_type": type(headers).__name__},
        )
    if len(headers) > MAX_HEADERS:
        raise EnvelopeValidationError(
            f"headers must not contain more than {MAX_HEADERS} entries",
            field="headers",
            reason="too_many_headers",
            details={"count": len(headers), "limit": MAX_HEADERS},
        )
    normalized: dict[str, str] = {}
    seen_lower: set[str] = set()
    for name, value in headers.items():
        if not isinstance(name, str) or _HEADER_NAME_PATTERN.fullmatch(name) is None:
            raise EnvelopeValidationError(
                "header name is invalid",
                field="headers",
                reason="invalid_header_name",
                details={"header": repr(name)},
            )
        if len(name) > MAX_HEADER_NAME_LENGTH:
            raise EnvelopeValidationError(
                f"header name must not exceed {MAX_HEADER_NAME_LENGTH} characters",
                field="headers",
                reason="header_name_too_long",
                details={"header": name[:MAX_HEADER_NAME_LENGTH], "length": len(name)},
            )
        if not isinstance(value, str):
            raise EnvelopeValidationError(
                "header values must be strings",
                field="headers",
                reason="invalid_header_value",
                details={"header": name, "value_type": type(value).__name__},
            )
        if "\r" in value or "\n" in value or "\x00" in value:
            raise EnvelopeValidationError(
                "header values must not contain CR, LF, or NUL characters",
                field="headers",
                reason="invalid_header_value",
                details={"header": name},
            )
        if len(value) > MAX_HEADER_VALUE_LENGTH:
            raise EnvelopeValidationError(
                f"header value must not exceed {MAX_HEADER_VALUE_LENGTH} characters",
                field="headers",
                reason="header_value_too_long",
                details={"header": name, "length": len(value)},
            )
        lowered = name.lower()
        if lowered in seen_lower:
            raise EnvelopeValidationError(
                f"duplicate header name (case-insensitive): {name!r}",
                field="headers",
                reason="duplicate_header",
                details={"header": name},
            )
        seen_lower.add(lowered)
        normalized[name] = value
    return normalized


def _validate_int(
    value: object,
    *,
    field_name: str,
    minimum: int,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise EnvelopeValidationError(
            f"{field_name} must be an integer >= {minimum}",
            field=field_name,
            reason="invalid_integer",
            details={"value_type": type(value).__name__},
        )
    if maximum is not None and value > maximum:
        raise EnvelopeValidationError(
            f"{field_name} must be <= {maximum}",
            field=field_name,
            reason="integer_out_of_range",
            details={"value": value, "maximum": maximum},
        )
    return value


def _validate_priority(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EnvelopeValidationError(
            "priority must be an integer or Priority",
            field="priority",
            reason="invalid_priority",
            details={"value_type": type(value).__name__},
        )
    return int(value)


def _validate_sha256_hex(value: object, *, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise EnvelopeValidationError(
            f"{field_name} must be a lowercase 64-character SHA-256 digest",
            field=field_name,
            reason="invalid_checksum",
        )
    return value


def make_idempotency_key(workflow_id: str, run_id: str, node_id: str) -> str:
    """Return a deterministic attempt-independent task idempotency key."""

    workflow = _validate_text(workflow_id, field_name="workflow_id")
    run = _validate_text(run_id, field_name="run_id")
    node = _validate_text(node_id, field_name="node_id")
    material = _IDEMPOTENCY_SEPARATOR.join((workflow, run, node)).encode("utf-8")
    digest = hashlib.sha256(material).hexdigest()
    return f"task:{digest}"


def _format_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _envelope_checksum_body(envelope: TaskEnvelope) -> dict[str, Any]:
    return {
        "task_id": envelope.task_id,
        "workflow_id": envelope.workflow_id,
        "run_id": envelope.run_id,
        "node_id": envelope.node_id,
        "tenant_id": envelope.tenant_id,
        "payload": envelope.payload,
        "headers": envelope.headers,
        "priority": int(envelope.priority),
        "attempt": envelope.attempt,
        "max_attempts": envelope.max_attempts,
        "created_at": _format_datetime(envelope.created_at),
        "deadline": _format_datetime(envelope.deadline),
        "idempotency_key": envelope.idempotency_key,
        "fencing_token": envelope.fencing_token,
        "trace_id": envelope.trace_id,
        "span_id": envelope.span_id,
        "schema_version": envelope.schema_version,
    }


def compute_envelope_checksum(envelope: TaskEnvelope) -> str:
    """Return the canonical SHA-256 checksum for an envelope's current fields."""

    encoded = json.dumps(
        _envelope_checksum_body(envelope),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class TaskEnvelope:
    """Immutable, validated description of one distributed task attempt."""

    task_id: str
    workflow_id: str
    run_id: str
    node_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    priority: int = Priority.NORMAL
    attempt: int = 1
    max_attempts: int = 3
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    deadline: datetime | None = None
    idempotency_key: str = ""
    fencing_token: int = 0
    tenant_id: str | None = None
    trace_id: str | None = None
    span_id: str | None = None
    schema_version: int = DEFAULT_SCHEMA_VERSION
    checksum: str | None = None

    def __post_init__(self) -> None:
        task_id = _validate_text(self.task_id, field_name="task_id")
        workflow_id = _validate_text(self.workflow_id, field_name="workflow_id")
        run_id = _validate_text(self.run_id, field_name="run_id")
        node_id = _validate_text(self.node_id, field_name="node_id")
        tenant_id = _validate_optional_text(self.tenant_id, field_name="tenant_id")
        trace_id = _validate_optional_text(
            self.trace_id,
            field_name="trace_id",
            max_length=MAX_TRACE_ID_LENGTH,
        )
        span_id = _validate_optional_text(
            self.span_id,
            field_name="span_id",
            max_length=MAX_SPAN_ID_LENGTH,
        )
        payload = _validate_payload(self.payload, max_payload_bytes=MAX_PAYLOAD_BYTES)
        headers = _validate_headers(self.headers)
        priority = _validate_priority(self.priority)
        max_attempts = _validate_int(
            self.max_attempts,
            field_name="max_attempts",
            minimum=1,
            maximum=MAX_ATTEMPTS_LIMIT,
        )
        attempt = _validate_int(self.attempt, field_name="attempt", minimum=1)
        if attempt > max_attempts:
            raise EnvelopeValidationError(
                "attempt must not exceed max_attempts",
                field="attempt",
                reason="attempt_exceeds_max_attempts",
                details={"attempt": attempt, "max_attempts": max_attempts},
            )
        created_at = _normalize_timestamp(self.created_at, field_name="created_at")
        deadline = (
            None
            if self.deadline is None
            else _normalize_timestamp(self.deadline, field_name="deadline")
        )
        if deadline is not None and deadline <= created_at:
            raise EnvelopeValidationError(
                "deadline must be later than created_at",
                field="deadline",
                reason="deadline_not_after_created_at",
                details={"created_at": created_at.isoformat(), "deadline": deadline.isoformat()},
            )
        fencing_token = _validate_int(
            self.fencing_token,
            field_name="fencing_token",
            minimum=0,
        )
        schema_version = _validate_int(
            self.schema_version,
            field_name="schema_version",
            minimum=1,
        )
        idempotency_key = (
            make_idempotency_key(workflow_id, run_id, node_id)
            if self.idempotency_key == ""
            else _validate_text(
                self.idempotency_key,
                field_name="idempotency_key",
                max_length=MAX_IDEMPOTENCY_KEY_LENGTH,
            )
        )
        object.__setattr__(self, "task_id", task_id)
        object.__setattr__(self, "workflow_id", workflow_id)
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "node_id", node_id)
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "trace_id", trace_id)
        object.__setattr__(self, "span_id", span_id)
        object.__setattr__(self, "payload", payload)
        object.__setattr__(self, "headers", headers)
        object.__setattr__(self, "priority", priority)
        object.__setattr__(self, "attempt", attempt)
        object.__setattr__(self, "max_attempts", max_attempts)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "deadline", deadline)
        object.__setattr__(self, "idempotency_key", idempotency_key)
        object.__setattr__(self, "fencing_token", fencing_token)
        object.__setattr__(self, "schema_version", schema_version)
        calculated_checksum = compute_envelope_checksum(self)
        if self.checksum is None:
            object.__setattr__(self, "checksum", calculated_checksum)
        else:
            supplied_checksum = _validate_sha256_hex(
                self.checksum,
                field_name="checksum",
            )
            if supplied_checksum != calculated_checksum:
                raise EnvelopeValidationError(
                    "checksum does not match envelope contents",
                    field="checksum",
                    reason="checksum_mismatch",
                    details={
                        "expected": calculated_checksum,
                        "actual": supplied_checksum,
                    },
                )
            object.__setattr__(self, "checksum", supplied_checksum)

    def is_expired(self, now: datetime | None = None) -> bool:
        """Return whether the deadline has passed at *now* (inclusive)."""

        if self.deadline is None:
            return False
        current = (
            datetime.now(timezone.utc)
            if now is None
            else _normalize_timestamp(now, field_name="now")
        )
        return current >= self.deadline

    def remaining_seconds(self, now: datetime | None = None) -> float | None:
        """Return seconds until the deadline, clamped to zero, or ``None``."""

        if self.deadline is None:
            return None
        current = (
            datetime.now(timezone.utc)
            if now is None
            else _normalize_timestamp(now, field_name="now")
        )
        return max(0.0, (self.deadline - current).total_seconds())

    def next_attempt(
        self,
        *,
        base_delay: float = 1.0,
        multiplier: float = 2.0,
        max_delay: float = 300.0,
    ) -> TaskEnvelope | None:
        """Return the next attempt envelope, or ``None`` when retries are exhausted."""

        for name, value, minimum in (
            ("base_delay", base_delay, 0.0),
            ("multiplier", multiplier, 1.0),
            ("max_delay", max_delay, 0.0),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) < minimum
            ):
                raise EnvelopeValidationError(
                    f"{name} must be a finite number >= {minimum}",
                    field=name,
                    reason="invalid_backoff",
                )
        if self.attempt >= self.max_attempts:
            return None
        exponent = max(0, self.attempt - 1)
        delay = min(float(max_delay), float(base_delay) * (float(multiplier) ** exponent))
        try:
            scheduled_at = self.created_at + timedelta(seconds=delay)
        except (OverflowError, ValueError) as exc:
            raise EnvelopeValidationError(
                "computed retry time is outside the supported datetime range",
                field="created_at",
                reason="invalid_backoff",
            ) from exc
        return self.with_attempt(self.attempt + 1, created_at=scheduled_at)

    def with_attempt(
        self,
        attempt: int,
        *,
        task_id: str | None = None,
        created_at: datetime | None = None,
    ) -> TaskEnvelope:
        """Return a copy for *attempt*, preserving the idempotency key."""

        normalized_attempt = _validate_int(
            attempt,
            field_name="attempt",
            minimum=1,
            maximum=self.max_attempts,
        )
        if normalized_attempt < self.attempt:
            raise EnvelopeValidationError(
                "attempt cannot move backwards",
                field="attempt",
                reason="attempt_regression",
                details={"current": self.attempt, "requested": normalized_attempt},
            )
        return replace(
            self,
            task_id=(
                f"{self.task_id}-attempt-{normalized_attempt}"
                if task_id is None and normalized_attempt != self.attempt
                else self.task_id if task_id is None else task_id
            ),
            attempt=normalized_attempt,
            created_at=self.created_at if created_at is None else created_at,
            checksum=None,
        )

    def ordering_key(self) -> tuple[int, float, datetime, str]:
        """Return a sort key: higher priority first, then deadline, then creation."""

        deadline_key = (
            float("inf")
            if self.deadline is None
            else self.deadline.timestamp()
        )
        return (-self.priority, deadline_key, self.created_at, self.task_id)


def new_envelope(
    *,
    task_id: str,
    workflow_id: str,
    run_id: str,
    node_id: str,
    payload: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    priority: int | Priority = Priority.NORMAL,
    attempt: int = 1,
    max_attempts: int = 3,
    created_at: datetime | None = None,
    deadline: datetime | None = None,
    idempotency_key: str | None = None,
    fencing_token: int = 0,
    tenant_id: str | None = None,
    trace_id: str | None = None,
    span_id: str | None = None,
    schema_version: int = DEFAULT_SCHEMA_VERSION,
) -> TaskEnvelope:
    """Create a validated envelope with a deterministic idempotency key.

    The key depends on ``workflow_id``, ``run_id`` and ``node_id`` only, so
    retries and attempt-specific task IDs share the same logical identity.
    """

    resolved_created_at = (
        datetime.now(timezone.utc) if created_at is None else created_at
    )
    resolved_key = (
        make_idempotency_key(workflow_id, run_id, node_id)
        if idempotency_key is None
        else idempotency_key
    )
    return TaskEnvelope(
        task_id=task_id,
        workflow_id=workflow_id,
        run_id=run_id,
        node_id=node_id,
        payload={} if payload is None else payload,
        headers={} if headers is None else headers,
        priority=priority,
        attempt=attempt,
        max_attempts=max_attempts,
        created_at=resolved_created_at,
        deadline=deadline,
        idempotency_key=resolved_key,
        fencing_token=fencing_token,
        tenant_id=tenant_id,
        trace_id=trace_id,
        span_id=span_id,
        schema_version=schema_version,
    )


__all__ = [
    "DEFAULT_SCHEMA_VERSION",
    "MAX_ATTEMPTS_LIMIT",
    "MAX_HEADERS",
    "MAX_HEADER_NAME_LENGTH",
    "MAX_HEADER_VALUE_LENGTH",
    "MAX_IDEMPOTENCY_KEY_LENGTH",
    "MAX_IDENTIFIER_LENGTH",
    "MAX_PAYLOAD_BYTES",
    "MAX_SPAN_ID_LENGTH",
    "MAX_TRACE_ID_LENGTH",
    "Priority",
    "SUPPORTED_SCHEMA_VERSION",
    "TaskEnvelope",
    "compute_envelope_checksum",
    "make_idempotency_key",
    "new_envelope",
]
