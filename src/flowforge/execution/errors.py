"""Typed errors raised by FlowForge distributed execution primitives."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError


class ExecutionError(FlowForgeError):
    """Base class for distributed execution errors."""

    code = "EXECUTION_ERROR"


class ExecutionValidationError(ValidationError, ExecutionError):
    """Raised when distributed execution input fails validation."""

    code = "EXECUTION_VALIDATION_ERROR"


class EnvelopeError(ExecutionError):
    """Base class for task envelope errors."""

    code = "ENVELOPE_ERROR"


class EnvelopeValidationError(ValidationError, EnvelopeError):
    """Raised when a task envelope violates model invariants."""

    code = "ENVELOPE_VALIDATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.field = field
        self.reason = reason
        merged: dict[str, Any] = dict(details) if details is not None else {}
        if field is not None:
            merged.setdefault("field", field)
        if reason is not None:
            merged.setdefault("reason", reason)
        super().__init__(message, details=merged)


class EnvelopeSerializationError(EnvelopeValidationError):
    """Base class for canonical envelope encoding and decoding failures."""

    code = "ENVELOPE_SERIALIZATION_ERROR"


class DuplicateKeyError(EnvelopeSerializationError):
    """Raised when decoded JSON contains a duplicate object key."""

    code = "ENVELOPE_DUPLICATE_KEY"

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(
            f"Envelope JSON contains duplicate key {key!r}",
            reason="duplicate_key",
            details={"key": key},
        )


class ChecksumMismatchError(EnvelopeSerializationError):
    """Raised when an envelope checksum does not match its canonical body."""

    code = "ENVELOPE_CHECKSUM_MISMATCH"

    def __init__(self, *, expected: str, actual: str) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            "Envelope checksum verification failed",
            reason="checksum_mismatch",
            details={"expected": expected, "actual": actual},
        )


class UnsupportedSchemaVersionError(EnvelopeSerializationError):
    """Raised when an envelope uses an unsupported schema version."""

    code = "ENVELOPE_UNSUPPORTED_SCHEMA_VERSION"

    def __init__(
        self,
        version: object,
        *,
        supported: int,
        forward: bool = False,
    ) -> None:
        self.version = version
        self.supported = supported
        self.forward = forward
        direction = "newer" if forward else "unsupported"
        super().__init__(
            f"Envelope schema version {version!r} is {direction}; "
            f"this runtime supports version {supported}",
            reason="forward_schema_version" if forward else "unsupported_schema_version",
            details={"version": repr(version), "supported": supported, "forward": forward},
        )


class EnvelopeSizeError(EnvelopeSerializationError):
    """Raised when encoded or decoded envelope bytes exceed a configured cap."""

    code = "ENVELOPE_TOO_LARGE"

    def __init__(self, *, size: int, limit: int) -> None:
        self.size = size
        self.limit = limit
        super().__init__(
            f"Envelope size {size} bytes exceeds limit of {limit} bytes",
            reason="size_limit_exceeded",
            details={"size": size, "limit": limit},
        )


class EnvelopeCompressionError(EnvelopeSerializationError):
    """Raised when compressed envelope bytes are malformed."""

    code = "ENVELOPE_COMPRESSION_ERROR"


class DecompressionLimitError(EnvelopeCompressionError):
    """Raised when decompression would exceed the configured output cap."""

    code = "ENVELOPE_DECOMPRESSION_LIMIT"

    def __init__(self, *, limit: int) -> None:
        self.limit = limit
        super().__init__(
            f"Compressed envelope exceeds decompression limit of {limit} bytes",
            reason="decompression_limit_exceeded",
            details={"limit": limit},
        )


class ResultError(ExecutionError):
    """Base class for task result storage errors."""

    code = "RESULT_ERROR"


class ResultValidationError(ValidationError, ResultError):
    """Raised when a task result or result-store request is invalid."""

    code = "RESULT_VALIDATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.field = field
        self.reason = reason
        merged: dict[str, Any] = dict(details) if details is not None else {}
        if field is not None:
            merged.setdefault("field", field)
        if reason is not None:
            merged.setdefault("reason", reason)
        super().__init__(message, details=merged)


class ResultConflictError(ResultError):
    """Raised when a different result is written with the same fencing token."""

    code = "RESULT_CONFLICT"

    def __init__(self, task_id: str, *, fencing_token: int) -> None:
        self.task_id = task_id
        self.fencing_token = fencing_token
        super().__init__(
            f"Result for task {task_id!r} already exists with fencing token "
            f"{fencing_token} and different content",
            details={"task_id": task_id, "fencing_token": fencing_token},
        )


class StaleFencingTokenError(ResultError):
    """Raised when a result write uses a fencing token older than stored state."""

    code = "RESULT_STALE_FENCING_TOKEN"

    def __init__(
        self,
        task_id: str,
        *,
        provided: int,
        stored: int,
    ) -> None:
        self.task_id = task_id
        self.provided = provided
        self.stored = stored
        super().__init__(
            f"Result write for task {task_id!r} used stale fencing token "
            f"{provided}; stored token is {stored}",
            details={
                "task_id": task_id,
                "provided_fencing_token": provided,
                "stored_fencing_token": stored,
            },
        )


class ResultStoreError(ResultError):
    """Base class for result-store backend failures."""

    code = "RESULT_STORE_ERROR"


class HashingError(ExecutionError):
    """Base class for deterministic hashing and sharding failures."""

    code = "HASHING_ERROR"


class HashRingError(HashingError):
    """Base class for consistent hash-ring operation failures."""

    code = "HASH_RING_ERROR"


class EmptyRingError(HashRingError):
    """Raised when a lookup targets an empty hash ring or node set."""

    code = "EMPTY_HASH_RING"

    def __init__(self, operation: str = "lookup", *, ring_name: str | None = None) -> None:
        self.operation = operation
        self.ring_name = ring_name
        target = "hash ring" if ring_name is None else f"hash ring {ring_name!r}"
        super().__init__(
            f"Cannot perform {operation} on empty {target}",
            details={"operation": operation, "ring_name": ring_name},
        )


class RoutingError(ExecutionError):
    """Base class for worker routing failures."""

    code = "ROUTING_ERROR"


class NoEligibleWorkerError(RoutingError):
    """Raised when filters and circuit breakers exclude every worker."""

    code = "NO_ELIGIBLE_WORKER"

    def __init__(
        self,
        key: str,
        *,
        policy: str | None = None,
        reasons: Mapping[str, str] | None = None,
    ) -> None:
        self.key = key
        self.policy = policy
        self.reasons: Mapping[str, str] = dict(reasons) if reasons is not None else {}
        if self.reasons:
            rendered = ", ".join(
                f"{worker_id}={reason}" for worker_id, reason in sorted(self.reasons.items())
            )
            suffix = f": {rendered}"
        else:
            suffix = ""
        super().__init__(
            f"No eligible worker for key {key!r}{suffix}",
            details={
                "key": key,
                "policy": policy,
                "reasons": dict(self.reasons),
            },
        )


class DuplicateWorkerError(RoutingError):
    """Raised when registering a worker ID that is already present."""

    code = "DUPLICATE_WORKER"

    def __init__(self, worker_id: str) -> None:
        self.worker_id = worker_id
        super().__init__(
            f"Worker {worker_id!r} is already registered",
            details={"worker_id": worker_id},
        )


class UnknownWorkerError(RoutingError):
    """Raised when an operation targets an unregistered worker ID."""

    code = "UNKNOWN_WORKER"

    def __init__(self, worker_id: str, *, operation: str = "access") -> None:
        self.worker_id = worker_id
        self.operation = operation
        super().__init__(
            f"Unknown worker {worker_id!r} during {operation}",
            details={"worker_id": worker_id, "operation": operation},
        )


def describe_error(exc: BaseException) -> tuple[str, str]:
    """Return a stable code and safe message for any exception."""

    if isinstance(exc, FlowForgeError):
        return exc.code, exc.message
    return type(exc).__name__, str(exc) or type(exc).__name__


__all__ = [
    "ChecksumMismatchError",
    "DecompressionLimitError",
    "DuplicateKeyError",
    "DuplicateWorkerError",
    "EmptyRingError",
    "EnvelopeCompressionError",
    "EnvelopeError",
    "EnvelopeSerializationError",
    "EnvelopeSizeError",
    "EnvelopeValidationError",
    "ExecutionError",
    "ExecutionValidationError",
    "HashRingError",
    "HashingError",
    "NoEligibleWorkerError",
    "ResultConflictError",
    "ResultError",
    "ResultStoreError",
    "ResultValidationError",
    "RoutingError",
    "StaleFencingTokenError",
    "UnknownWorkerError",
    "UnsupportedSchemaVersionError",
    "describe_error",
]
