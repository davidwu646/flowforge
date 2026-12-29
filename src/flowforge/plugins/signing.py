"""HMAC-SHA256 signing and verification helpers for plugin manifests."""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .integrity import IntegrityError, canonical_json_bytes

SIGNATURE_VERSION = "v1"
SIGNATURE_PREFIX = f"{SIGNATURE_VERSION}:"
MIN_KEY_LENGTH = 16

_HEX_SIGNATURE_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


class SigningError(ValueError):
    """Raised when plugin manifest signing input or signature data is invalid."""


def validate_key(key: bytes, *, name: str = "key") -> bytes:
    """Validate that a signing key is bytes and meets the minimum length."""
    if not isinstance(key, bytes):
        raise SigningError(
            f"{name} must be bytes, got {type(key).__name__}"
        )
    if len(key) < MIN_KEY_LENGTH:
        raise SigningError(
            f"{name} must be at least {MIN_KEY_LENGTH} bytes long, "
            f"got {len(key)}"
        )
    return key


def parse_signature(signature: str) -> tuple[str, str]:
    """Parse and validate a ``v1:<64 hex characters>`` signature string."""
    if not isinstance(signature, str):
        raise SigningError(
            f"Signature must be a string, got {type(signature).__name__}"
        )
    version, separator, digest = signature.partition(":")
    if not separator:
        raise SigningError("Signature must use the 'v1:<hex>' format")
    if version != SIGNATURE_VERSION:
        raise SigningError(
            f"Unsupported signature version {version!r}; "
            f"expected {SIGNATURE_VERSION!r}"
        )
    if _HEX_SIGNATURE_PATTERN.fullmatch(digest) is None:
        raise SigningError(
            "Signature digest must be exactly 64 hexadecimal characters"
        )
    return version, digest.lower()


def _canonical_payload(payload: Mapping[str, Any]) -> bytes:
    try:
        return canonical_json_bytes(payload)
    except IntegrityError as exc:
        raise SigningError(f"Manifest payload is invalid: {exc}") from exc


def _hmac_hex(payload_bytes: bytes, key: bytes) -> str:
    return hmac.new(key, payload_bytes, hashlib.sha256).hexdigest()


def sign_manifest(payload: Mapping[str, Any], key: bytes) -> str:
    """Sign a plugin manifest payload using HMAC-SHA256.

    The payload is serialized using the canonical JSON rules from
    :mod:`flowforge.plugins.integrity`, and the returned signature uses the
    versioned ``v1:<hex>`` format.
    """
    validated_key = validate_key(key)
    payload_bytes = _canonical_payload(payload)
    digest = _hmac_hex(payload_bytes, validated_key)
    return f"{SIGNATURE_PREFIX}{digest}"


def verify_signature(
    payload: Mapping[str, Any],
    signature: str,
    key: bytes,
) -> bool:
    """Verify a manifest signature against one key in constant time.

    Malformed signatures, unsupported versions, invalid keys, and invalid
    payloads raise :class:`SigningError`. A well-formed signature that does not
    match the payload and key returns ``False``.
    """
    validated_key = validate_key(key)
    _, expected_hex = parse_signature(signature)
    payload_bytes = _canonical_payload(payload)
    actual_hex = _hmac_hex(payload_bytes, validated_key)
    return hmac.compare_digest(actual_hex, expected_hex)


def _validate_keys(keys: Sequence[bytes]) -> list[bytes]:
    if isinstance(keys, (str, bytes, bytearray, memoryview)) or not isinstance(
        keys, Iterable
    ):
        raise SigningError("keys must be an iterable of signing keys")

    validated = [
        validate_key(key, name=f"keys[{index}]")
        for index, key in enumerate(keys)
    ]
    if not validated:
        raise SigningError("keys must contain at least one signing key")
    return validated


def verify_with_keys(
    payload: Mapping[str, Any],
    signature: str,
    keys: Sequence[bytes],
) -> bool:
    """Verify a signature against multiple keys during key rotation.

    Every supplied key is validated before verification. All candidate HMACs
    are checked so matching does not short-circuit at the first valid key.
    Malformed input raises :class:`SigningError`; a well-formed signature that
    matches none of the keys returns ``False``.
    """
    validated_keys = _validate_keys(keys)
    _, expected_hex = parse_signature(signature)
    payload_bytes = _canonical_payload(payload)

    matched = False
    for key in validated_keys:
        actual_hex = _hmac_hex(payload_bytes, key)
        matched |= hmac.compare_digest(actual_hex, expected_hex)
    return matched


__all__ = [
    "MIN_KEY_LENGTH",
    "SIGNATURE_PREFIX",
    "SIGNATURE_VERSION",
    "SigningError",
    "parse_signature",
    "sign_manifest",
    "validate_key",
    "verify_signature",
    "verify_with_keys",
]
