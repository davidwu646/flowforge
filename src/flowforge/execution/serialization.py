"""Canonical, checksummed serialization for distributed task envelopes."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import zlib
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Final

from .envelope import (
    DEFAULT_SCHEMA_VERSION,
    SUPPORTED_SCHEMA_VERSION,
    TaskEnvelope,
    compute_envelope_checksum,
)
from .errors import (
    ChecksumMismatchError,
    DecompressionLimitError,
    DuplicateKeyError,
    EnvelopeCompressionError,
    EnvelopeSerializationError,
    EnvelopeSizeError,
    EnvelopeValidationError,
    UnsupportedSchemaVersionError,
)

ENVELOPE_SCHEMA_VERSION: Final[int] = DEFAULT_SCHEMA_VERSION
MAX_ENVELOPE_BYTES: Final[int] = 2 * 1024 * 1024
MAX_DECOMPRESSED_BYTES: Final[int] = MAX_ENVELOPE_BYTES
COMPRESSION_MAGIC: Final[bytes] = b"FFEZ\x01"
_ENVELOPE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "task_id",
        "workflow_id",
        "run_id",
        "node_id",
        "tenant_id",
        "payload",
        "headers",
        "priority",
        "attempt",
        "max_attempts",
        "created_at",
        "deadline",
        "idempotency_key",
        "fencing_token",
        "trace_id",
        "span_id",
        "schema_version",
        "checksum",
    }
)


def _reject_non_finite_constant(value: str) -> Any:
    raise EnvelopeSerializationError(
        f"Non-finite JSON number {value!r} is not allowed",
        reason="non_finite_number",
    )


def _parse_finite_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise EnvelopeSerializationError(
            f"Non-finite JSON number {value!r} is not allowed",
            reason="non_finite_number",
        )
    return parsed


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError(key)
        result[key] = value
    return result


def _validate_json_value(value: object, *, path: str) -> None:
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, int) and not isinstance(value, bool):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise EnvelopeSerializationError(
                f"JSON value at {path} is not finite",
                reason="non_finite_number",
                details={"path": path},
            )
        return
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if not isinstance(key, str):
                raise EnvelopeSerializationError(
                    f"JSON object keys must be strings (at {path})",
                    reason="non_string_key",
                    details={"path": path, "key_type": type(key).__name__},
                )
            _validate_json_value(nested, path=f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, nested in enumerate(value):
            _validate_json_value(nested, path=f"{path}[{index}]")
        return
    raise EnvelopeSerializationError(
        f"Value at {path} is not JSON-compatible: {type(value).__name__}",
        reason="non_json_value",
        details={"path": path, "value_type": type(value).__name__},
    )


def canonical_json(value: object) -> str:
    """Encode *value* as canonical compact JSON with sorted object keys.

    The encoder rejects non-finite numbers and non-JSON values. It is used as
    the byte-stable representation for envelope checksums.
    """

    _validate_json_value(value, path="$")
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise EnvelopeSerializationError(
            "Value cannot be encoded as canonical JSON",
            reason="json_encode_failed",
        ) from exc


def parse_canonical_json(text: str) -> Any:
    """Decode JSON text, rejecting duplicate keys and non-finite numbers."""

    if not isinstance(text, str):
        raise EnvelopeSerializationError(
            "JSON input must be a string",
            reason="invalid_input_type",
            details={"value_type": type(text).__name__},
        )
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_non_finite_constant,
            parse_float=_parse_finite_float,
        )
    except DuplicateKeyError:
        raise
    except EnvelopeSerializationError:
        raise
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise EnvelopeSerializationError(
            "Envelope is not valid JSON",
            reason="invalid_json",
        ) from exc


def _format_datetime(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise EnvelopeSerializationError(
            f"{field_name} must be an ISO-8601 timestamp string",
            field=field_name,
            reason="invalid_datetime",
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EnvelopeSerializationError(
            f"{field_name} is not a valid ISO-8601 timestamp",
            field=field_name,
            reason="invalid_datetime",
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise EnvelopeSerializationError(
            f"{field_name} must include a timezone offset",
            field=field_name,
            reason="naive_datetime",
        )
    if parsed.tzinfo is timezone.utc and not value.endswith(("Z", "+00:00", "-00:00")):
        raise EnvelopeSerializationError(
            f"{field_name} has an invalid UTC offset",
            field=field_name,
            reason="invalid_datetime",
        )
    return parsed.astimezone(timezone.utc)


def _checksum_for_document(document: Mapping[str, Any]) -> str:
    body = {key: value for key, value in document.items() if key != "checksum"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def envelope_to_dict(
    envelope: TaskEnvelope,
    *,
    include_checksum: bool = True,
) -> dict[str, Any]:
    """Convert an envelope to its canonical wire dictionary."""

    if not isinstance(envelope, TaskEnvelope):
        raise EnvelopeSerializationError(
            "Expected a TaskEnvelope",
            reason="invalid_input_type",
            details={"value_type": type(envelope).__name__},
        )
    document: dict[str, Any] = {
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
        "deadline": (
            None if envelope.deadline is None else _format_datetime(envelope.deadline)
        ),
        "idempotency_key": envelope.idempotency_key,
        "fencing_token": envelope.fencing_token,
        "trace_id": envelope.trace_id,
        "span_id": envelope.span_id,
        "schema_version": envelope.schema_version,
    }
    calculated = _checksum_for_document(document)
    if envelope.checksum is not None and not hmac.compare_digest(
        envelope.checksum, calculated
    ):
        raise ChecksumMismatchError(expected=envelope.checksum, actual=calculated)
    if include_checksum:
        document["checksum"] = calculated
    return document


def envelope_from_dict(data: object) -> TaskEnvelope:
    """Validate and reconstruct a :class:`TaskEnvelope` from a wire dictionary."""

    if not isinstance(data, Mapping):
        raise EnvelopeSerializationError(
            "Envelope document must be a JSON object",
            reason="invalid_document",
        )
    schema_version = data.get("schema_version")
    if isinstance(schema_version, bool) or not isinstance(schema_version, int):
        raise UnsupportedSchemaVersionError(schema_version, supported=SUPPORTED_SCHEMA_VERSION)
    if schema_version > SUPPORTED_SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            schema_version,
            supported=SUPPORTED_SCHEMA_VERSION,
            forward=True,
        )
    if schema_version != SUPPORTED_SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            schema_version,
            supported=SUPPORTED_SCHEMA_VERSION,
        )
    unknown = set(data) - _ENVELOPE_FIELDS
    if unknown:
        raise EnvelopeSerializationError(
            "Envelope document contains unknown fields",
            reason="unknown_fields",
            details={"fields": sorted(str(field) for field in unknown)},
        )
    required = _ENVELOPE_FIELDS - {"checksum", "deadline", "tenant_id", "trace_id", "span_id"}
    missing = required - set(data)
    if missing:
        raise EnvelopeSerializationError(
            "Envelope document is missing required fields",
            reason="missing_fields",
            details={"fields": sorted(missing)},
        )
    checksum = data.get("checksum")
    if not isinstance(checksum, str):
        raise EnvelopeSerializationError(
            "Envelope document must include a checksum",
            field="checksum",
            reason="missing_checksum",
        )
    calculated = _checksum_for_document(data)
    if not hmac.compare_digest(checksum, calculated):
        raise ChecksumMismatchError(expected=checksum, actual=calculated)
    created_at = _parse_datetime(data["created_at"], field_name="created_at")
    raw_deadline = data.get("deadline")
    deadline = (
        None
        if raw_deadline is None
        else _parse_datetime(raw_deadline, field_name="deadline")
    )
    return TaskEnvelope(
        task_id=data["task_id"],
        workflow_id=data["workflow_id"],
        run_id=data["run_id"],
        node_id=data["node_id"],
        tenant_id=data.get("tenant_id"),
        payload=data["payload"],
        headers=data["headers"],
        priority=data["priority"],
        attempt=data["attempt"],
        max_attempts=data["max_attempts"],
        created_at=created_at,
        deadline=deadline,
        idempotency_key=data["idempotency_key"],
        fencing_token=data["fencing_token"],
        trace_id=data.get("trace_id"),
        span_id=data.get("span_id"),
        schema_version=schema_version,
        checksum=calculated,
    )


def encode_envelope(envelope: TaskEnvelope, *, include_checksum: bool = True) -> str:
    """Encode *envelope* as canonical JSON text."""

    document = envelope_to_dict(envelope, include_checksum=include_checksum)
    return canonical_json(document)


def decode_envelope(
    text: str,
    *,
    max_bytes: int = MAX_ENVELOPE_BYTES,
) -> TaskEnvelope:
    """Decode canonical JSON text into a verified :class:`TaskEnvelope`."""

    if not isinstance(text, str):
        raise EnvelopeSerializationError(
            "JSON input must be a string",
            reason="invalid_input_type",
            details={"value_type": type(text).__name__},
        )
    wire_limit = _validate_byte_limit(max_bytes, field_name="max_bytes")
    encoded_size = len(text.encode("utf-8"))
    if encoded_size > wire_limit:
        raise EnvelopeSizeError(size=encoded_size, limit=wire_limit)
    document = parse_canonical_json(text)
    return envelope_from_dict(document)


def _validate_byte_limit(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EnvelopeSerializationError(
            f"{field_name} must be a positive integer",
            field=field_name,
            reason="invalid_limit",
        )
    return value


def _decompress_limited(
    compressed: bytes,
    *,
    max_bytes: int,
    wire_limit: int,
) -> bytes:
    if len(compressed) > wire_limit:
        raise EnvelopeSizeError(size=len(compressed), limit=wire_limit)
    try:
        decompressor = zlib.decompressobj()
        chunks: list[bytes] = []
        total = 0
        pending = compressed
        while pending:
            remaining = max_bytes - total
            chunk = decompressor.decompress(pending, remaining + 1)
            total += len(chunk)
            if total > max_bytes:
                raise DecompressionLimitError(limit=max_bytes)
            if chunk:
                chunks.append(chunk)
            pending = decompressor.unconsumed_tail
            if pending and remaining == 0:
                raise DecompressionLimitError(limit=max_bytes)
        tail = decompressor.flush()
        total += len(tail)
        if total > max_bytes:
            raise DecompressionLimitError(limit=max_bytes)
        if tail:
            chunks.append(tail)
        if not decompressor.eof:
            raise EnvelopeCompressionError(
                "Compressed envelope is truncated",
                reason="truncated_compressed_data",
            )
        if decompressor.unused_data:
            raise EnvelopeCompressionError(
                "Compressed envelope contains trailing data",
                reason="trailing_compressed_data",
            )
        return b"".join(chunks)
    except DecompressionLimitError:
        raise
    except EnvelopeCompressionError:
        raise
    except zlib.error as exc:
        raise EnvelopeCompressionError(
            "Compressed envelope is malformed",
            reason="invalid_compressed_data",
        ) from exc


def encode_to_bytes(
    envelope: TaskEnvelope,
    *,
    compress: bool = False,
    max_bytes: int = MAX_ENVELOPE_BYTES,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> bytes:
    """Encode an envelope to UTF-8 bytes, optionally with bounded zlib compression."""

    wire_limit = _validate_byte_limit(max_bytes, field_name="max_bytes")
    decompressed_limit = _validate_byte_limit(
        max_decompressed_bytes,
        field_name="max_decompressed_bytes",
    )
    raw = encode_envelope(envelope).encode("utf-8")
    if len(raw) > decompressed_limit:
        raise EnvelopeSizeError(size=len(raw), limit=decompressed_limit)
    if len(raw) > wire_limit:
        raise EnvelopeSizeError(size=len(raw), limit=wire_limit)
    if not compress:
        return raw
    try:
        payload = zlib.compress(raw, level=6)
    except zlib.error as exc:
        raise EnvelopeCompressionError(
            "Envelope compression failed",
            reason="compression_failed",
        ) from exc
    encoded = COMPRESSION_MAGIC + payload
    if len(encoded) > wire_limit:
        raise EnvelopeSizeError(size=len(encoded), limit=wire_limit)
    return encoded


def decode_from_bytes(
    data: bytes | bytearray | memoryview,
    *,
    max_bytes: int = MAX_ENVELOPE_BYTES,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> TaskEnvelope:
    """Decode envelope bytes, transparently handling the optional zlib prefix."""

    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise EnvelopeSerializationError(
            "Envelope input must be bytes-like",
            reason="invalid_input_type",
            details={"value_type": type(data).__name__},
        )
    wire_limit = _validate_byte_limit(max_bytes, field_name="max_bytes")
    decompressed_limit = _validate_byte_limit(
        max_decompressed_bytes,
        field_name="max_decompressed_bytes",
    )
    raw_bytes = bytes(data)
    if len(raw_bytes) > wire_limit:
        raise EnvelopeSizeError(size=len(raw_bytes), limit=wire_limit)
    if raw_bytes.startswith(COMPRESSION_MAGIC):
        raw_bytes = _decompress_limited(
            raw_bytes[len(COMPRESSION_MAGIC) :],
            max_bytes=decompressed_limit,
            wire_limit=wire_limit,
        )
    elif len(raw_bytes) > decompressed_limit:
        raise EnvelopeSizeError(size=len(raw_bytes), limit=decompressed_limit)
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EnvelopeSerializationError(
            "Envelope bytes are not valid UTF-8",
            reason="invalid_utf8",
        ) from exc
    return decode_envelope(text)


def compute_checksum(envelope: TaskEnvelope) -> str:
    """Return the canonical SHA-256 checksum for *envelope*."""

    if not isinstance(envelope, TaskEnvelope):
        raise EnvelopeSerializationError(
            "Expected a TaskEnvelope",
            reason="invalid_input_type",
            details={"value_type": type(envelope).__name__},
        )
    return compute_envelope_checksum(envelope)


def verify_checksum(envelope: TaskEnvelope) -> bool:
    """Return whether an envelope's stored checksum matches its canonical body."""

    if not isinstance(envelope, TaskEnvelope):
        raise EnvelopeSerializationError(
            "Expected a TaskEnvelope",
            reason="invalid_input_type",
            details={"value_type": type(envelope).__name__},
        )
    if envelope.checksum is None:
        return False
    return hmac.compare_digest(envelope.checksum, compute_checksum(envelope))


# Descriptive aliases for callers that prefer explicit function names.
serialize_envelope = encode_envelope
deserialize_envelope = decode_envelope
encode = encode_to_bytes
decode = decode_from_bytes


__all__ = [
    "COMPRESSION_MAGIC",
    "ENVELOPE_SCHEMA_VERSION",
    "MAX_DECOMPRESSED_BYTES",
    "MAX_ENVELOPE_BYTES",
    "canonical_json",
    "compute_checksum",
    "decode",
    "decode_envelope",
    "decode_from_bytes",
    "deserialize_envelope",
    "encode",
    "encode_envelope",
    "encode_to_bytes",
    "envelope_from_dict",
    "envelope_to_dict",
    "parse_canonical_json",
    "serialize_envelope",
    "verify_checksum",
]
