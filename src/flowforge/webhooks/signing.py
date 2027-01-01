"""Stripe-style HMAC-SHA256 signing, verification, and secret rotation."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ._validation import (
    MAX_SECRET_LENGTH,
    canonical_json_bytes as _canonical_json_bytes,
    encode_body,
    ensure_utc,
    validate_secret,
)
from .errors import SignatureError, WebhookValidationError

SIGNATURE_HEADER = "X-FlowForge-Signature"
STRIPE_SIGNATURE_HEADER = SIGNATURE_HEADER
DEFAULT_TOLERANCE_SECONDS = 300
_HEADER_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass(frozen=True, slots=True)
class VerifiedSignature:
    """Result of a successful signature verification."""

    timestamp: int
    signatures: tuple[str, ...]
    matched_signature: str

    @property
    def age_seconds(self) -> int:
        return self.timestamp


def canonical_json(payload: Mapping[str, Any]) -> str:
    """Encode *payload* as deterministic, compact UTF-8 JSON text."""

    if not isinstance(payload, Mapping):
        raise WebhookValidationError(
            "payload must be a mapping",
            field="payload",
            reason="not_a_mapping",
        )
    return _canonical_json_bytes(payload, field_name="payload").decode("utf-8")


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Encode *payload* as deterministic, compact UTF-8 JSON bytes."""

    return canonical_json(payload).encode("utf-8")


def _coerce_timestamp(timestamp: object, *, field_name: str = "timestamp") -> int:
    if isinstance(timestamp, bool):
        raise WebhookValidationError(
            f"{field_name} must be an integer Unix timestamp or datetime",
            field=field_name,
            reason="invalid_timestamp",
        )
    if isinstance(timestamp, datetime):
        normalized = ensure_utc(timestamp, field_name=field_name)
        return int(normalized.timestamp())
    if isinstance(timestamp, int):
        if timestamp < 0:
            raise WebhookValidationError(
                f"{field_name} must not be negative",
                field=field_name,
                reason="invalid_timestamp",
            )
        return timestamp
    raise WebhookValidationError(
        f"{field_name} must be an integer Unix timestamp or datetime",
        field=field_name,
        reason="invalid_timestamp",
    )


def _now_timestamp(now: datetime | int | None) -> int:
    if now is None:
        return int(datetime.now(timezone.utc).timestamp())
    return _coerce_timestamp(now, field_name="now")


def compute_signature(secret: str, timestamp: int, body: bytes | bytearray | str) -> str:
    """Compute the hex HMAC-SHA256 digest over ``"<timestamp>.<body>"``."""

    validated_secret = validate_secret(secret)
    if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0:
        raise WebhookValidationError(
            "timestamp must be a non-negative integer",
            field="timestamp",
            reason="invalid_timestamp",
        )
    payload = encode_body(body)
    signed = str(timestamp).encode("ascii") + b"." + payload
    return hmac.new(
        validated_secret.encode("utf-8"),
        signed,
        hashlib.sha256,
    ).hexdigest()


def format_signature_header(
    timestamp: int,
    signatures: list[str] | tuple[str, ...],
) -> str:
    """Format ``t=<unix>,v1=<hex>[,v1=<hex>...]``."""

    validated_timestamp = _coerce_timestamp(timestamp)
    if not signatures:
        raise WebhookValidationError(
            "at least one signature is required",
            field="signatures",
            reason="missing_signature",
        )
    parts = [f"t={validated_timestamp}"]
    for signature in signatures:
        if not isinstance(signature, str) or re.fullmatch(r"[0-9a-f]{64}", signature) is None:
            raise WebhookValidationError(
                "signatures must be lowercase 64-character SHA-256 hex digests",
                field="signatures",
                reason="invalid_signature_format",
            )
        parts.append(f"v1={signature}")
    return ",".join(parts)


def sign(
    body: bytes | bytearray | str,
    secret: str,
    *,
    timestamp: datetime | int | None = None,
    previous_secret: str | None = None,
) -> str:
    """Produce a Stripe-style signature header.

    If *previous_secret* is supplied, both secrets are emitted as ``v1`` tags
    so receivers can migrate during a rotation window.
    """

    validated_secret = validate_secret(secret)
    ts = _now_timestamp(timestamp)
    signatures = [compute_signature(validated_secret, ts, body)]
    if previous_secret is not None:
        validated_previous = validate_secret(previous_secret, field_name="previous_secret")
        previous_signature = compute_signature(validated_previous, ts, body)
        if previous_signature != signatures[0]:
            signatures.append(previous_signature)
    return format_signature_header(ts, signatures)


def sign_with_rotation(
    body: bytes | bytearray | str,
    current_secret: str,
    *,
    timestamp: datetime | int | None = None,
    previous_secret: str | None = None,
    rotation_until: datetime | None = None,
    now: datetime | None = None,
    emit_previous: bool = False,
) -> str:
    """Sign with the current secret and, during rotation, the previous one."""

    ts = _now_timestamp(now if now is not None else timestamp)
    signing_timestamp = ts if timestamp is None else _coerce_timestamp(timestamp)
    include_previous = previous_secret is not None and (
        emit_previous
        or rotation_until is None
        or _coerce_timestamp(ts, field_name="now") <= int(ensure_utc(rotation_until, field_name="rotation_until").timestamp())
    )
    return sign(
        body,
        current_secret,
        timestamp=signing_timestamp,
        previous_secret=previous_secret if include_previous else None,
    )


def parse_signature_header(header: object) -> tuple[int, tuple[str, ...]]:
    """Parse a signature header into its timestamp and v1 signatures."""

    if not isinstance(header, str) or not header.strip():
        raise SignatureError(
            "Webhook signature header is missing or empty",
            reason="missing_header",
        )
    if len(header) > 4096:
        raise SignatureError(
            "Webhook signature header is too long",
            reason="malformed_header",
        )
    timestamp: int | None = None
    signatures: list[str] = []
    for raw_part in header.split(","):
        part = raw_part.strip()
        if not part or "=" not in part:
            raise SignatureError(
                "Webhook signature header contains a malformed token",
                reason="malformed_header",
            )
        key, value = part.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or _HEADER_TOKEN_PATTERN.fullmatch(key) is None or not value:
            raise SignatureError(
                "Webhook signature header contains a malformed token",
                reason="malformed_header",
            )
        if key == "t":
            if timestamp is not None:
                raise SignatureError(
                    "Webhook signature header contains duplicate timestamps",
                    reason="duplicate_timestamp",
                )
            if not value.isascii() or not value.isdigit():
                raise SignatureError(
                    "Webhook signature timestamp is not a Unix integer",
                    reason="invalid_timestamp",
                )
            timestamp = int(value)
        elif key == "v1":
            if re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
                raise SignatureError(
                    "Webhook signature v1 digest is malformed",
                    reason="malformed_digest",
                    timestamp=timestamp,
                )
            signatures.append(value.lower())
    if timestamp is None:
        raise SignatureError(
            "Webhook signature header is missing timestamp",
            reason="missing_timestamp",
        )
    if not signatures:
        raise SignatureError(
            "Webhook signature header is missing v1 signatures",
            reason="missing_signature",
            timestamp=timestamp,
        )
    return timestamp, tuple(dict.fromkeys(signatures))


def verify_signature(
    body: bytes | bytearray | str,
    signature_header: str,
    secret: str | bytes | bytearray,
    *,
    now: datetime | int | None = None,
    tolerance_seconds: int | float = DEFAULT_TOLERANCE_SECONDS,
    previous_secret: str | None = None,
) -> bool:
    """Return whether *signature_header* matches *secret* and is in tolerance."""

    try:
        verify_signature_or_raise(
            body,
            signature_header,
            secret,
            now=now,
            tolerance_seconds=tolerance_seconds,
            previous_secret=previous_secret,
        )
    except (SignatureError, WebhookValidationError):
        return False
    return True


def verify_signature_or_raise(
    body: bytes | bytearray | str,
    signature_header: str,
    secret: str | bytes | bytearray,
    *,
    now: datetime | int | None = None,
    tolerance_seconds: int | float = DEFAULT_TOLERANCE_SECONDS,
    previous_secret: str | None = None,
) -> VerifiedSignature:
    """Verify a signature header or raise :class:`SignatureError`."""

    if isinstance(tolerance_seconds, bool) or not isinstance(tolerance_seconds, (int, float)):
        raise WebhookValidationError(
            "tolerance_seconds must be a non-negative number",
            field="tolerance_seconds",
            reason="invalid_tolerance",
        )
    if not math.isfinite(float(tolerance_seconds)) or tolerance_seconds < 0:
        raise WebhookValidationError(
            "tolerance_seconds must be a non-negative number",
            field="tolerance_seconds",
            reason="invalid_tolerance",
        )
    if isinstance(secret, (bytes, bytearray)):
        secret_text = bytes(secret).decode("utf-8")
    else:
        secret_text = secret
    if not isinstance(secret_text, str) or not secret_text or len(secret_text) > MAX_SECRET_LENGTH:
        raise WebhookValidationError(
            "secret must be a non-empty string",
            field="secret",
            reason="invalid_secret",
        )
    timestamp, signatures = parse_signature_header(signature_header)
    current_ts = _now_timestamp(now)
    age = current_ts - timestamp
    if abs(age) > tolerance_seconds:
        raise SignatureError(
            "Webhook signature timestamp is outside the tolerance window",
            reason="timestamp_out_of_tolerance",
            timestamp=timestamp,
            details={
                "timestamp": timestamp,
                "now": current_ts,
                "age_seconds": age,
                "tolerance_seconds": tolerance_seconds,
            },
        )
    payload = encode_body(body)
    candidates = [secret_text]
    if previous_secret is not None:
        if not isinstance(previous_secret, str) or not previous_secret.strip() or len(previous_secret) > MAX_SECRET_LENGTH:
            raise WebhookValidationError(
                "previous_secret must be a non-empty string",
                field="previous_secret",
                reason="invalid_secret",
            )
        candidates.append(previous_secret)
    expected_values = [
        compute_signature(candidate, timestamp, payload) for candidate in candidates
    ]
    for expected in expected_values:
        for supplied in signatures:
            if hmac.compare_digest(expected, supplied):
                return VerifiedSignature(
                    timestamp=timestamp,
                    signatures=signatures,
                    matched_signature=supplied,
                )
    raise SignatureError(
        "Webhook signature verification failed",
        reason="invalid_signature",
        timestamp=timestamp,
        details={
            "timestamp": timestamp,
            "signature_count": len(signatures),
        },
    )


verify = verify_signature
verify_webhook = verify_signature
sign_payload = sign
header_for_payload = sign


__all__ = [
    "DEFAULT_TOLERANCE_SECONDS",
    "SIGNATURE_HEADER",
    "STRIPE_SIGNATURE_HEADER",
    "VerifiedSignature",
    "canonical_json",
    "canonical_json_bytes",
    "compute_signature",
    "format_signature_header",
    "header_for_payload",
    "parse_signature_header",
    "sign",
    "sign_payload",
    "sign_with_rotation",
    "verify",
    "verify_signature",
    "verify_signature_or_raise",
    "verify_webhook",
]
