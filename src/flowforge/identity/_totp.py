"""RFC 6238 TOTP and backup-code primitives for FlowForge identity."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
from collections.abc import Callable
from datetime import datetime
from urllib.parse import quote, urlencode

from ._validation import ensure_utc, utc_now
from .errors import IdentityValidationError, InvalidMfaSecretError

DEFAULT_TOTP_PERIOD = 30
DEFAULT_TOTP_DIGITS = 6
DEFAULT_TOTP_ALGORITHM = "sha1"
DEFAULT_TOTP_SECRET_BYTES = 20
DEFAULT_TOTP_DRIFT = 1
DEFAULT_BACKUP_CODE_COUNT = 10
DEFAULT_BACKUP_CODE_LENGTH = 10
SUPPORTED_TOTP_ALGORITHMS = frozenset({"sha1", "sha256", "sha512"})
BACKUP_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _coerce_algorithm(algorithm: object) -> str:
    if not isinstance(algorithm, str):
        raise IdentityValidationError(
            "algorithm must be a string",
            details={"field": "algorithm"},
        )
    normalized = algorithm.lower()
    if normalized not in SUPPORTED_TOTP_ALGORITHMS:
        raise IdentityValidationError(
            "algorithm must be one of: sha1, sha256, sha512",
            details={"field": "algorithm"},
        )
    return normalized


def _validate_totp_params(
    *,
    period: object,
    digits: object,
    algorithm: object,
    drift_windows: object = 0,
) -> tuple[int, int, str, int]:
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise IdentityValidationError(
            "period must be a positive integer",
            details={"field": "period"},
        )
    if isinstance(digits, bool) or not isinstance(digits, int) or not 6 <= digits <= 10:
        raise IdentityValidationError(
            "digits must be between 6 and 10",
            details={"field": "digits"},
        )
    if (
        isinstance(drift_windows, bool)
        or not isinstance(drift_windows, int)
        or drift_windows < 0
    ):
        raise IdentityValidationError(
            "drift_windows must be a non-negative integer",
            details={"field": "drift_windows"},
        )
    return period, digits, _coerce_algorithm(algorithm), drift_windows


def generate_totp_secret(
    byte_length: int = DEFAULT_TOTP_SECRET_BYTES,
    *,
    random_bytes: Callable[[int], bytes] | None = None,
) -> str:
    """Generate a base32-encoded TOTP secret."""

    if isinstance(byte_length, bool) or not isinstance(byte_length, int) or byte_length < 10:
        raise IdentityValidationError(
            "byte_length must be an integer of at least 10",
            details={"field": "byte_length"},
        )
    if random_bytes is not None and not callable(random_bytes):
        raise IdentityValidationError(
            "random_bytes must be callable",
            details={"field": "random_bytes"},
        )
    raw = random_bytes(byte_length) if random_bytes is not None else secrets.token_bytes(byte_length)
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < byte_length:
        raise IdentityValidationError(
            "random_bytes must return the requested number of bytes",
            details={"field": "random_bytes"},
        )
    return base64.b32encode(bytes(raw[:byte_length])).decode("ascii").rstrip("=")


def decode_totp_secret(secret: str) -> bytes:
    """Decode a base32 TOTP secret into raw key bytes."""

    if not isinstance(secret, str):
        raise InvalidMfaSecretError(reason="not_string")
    compact = "".join(secret.split()).replace("-", "").upper()
    if not compact:
        raise InvalidMfaSecretError(reason="empty")
    padding = "=" * ((8 - len(compact) % 8) % 8)
    try:
        decoded = base64.b32decode(compact + padding, casefold=False)
    except (binascii.Error, ValueError) as exc:
        raise InvalidMfaSecretError(reason="invalid_base32") from exc
    if not decoded:
        raise InvalidMfaSecretError(reason="empty")
    return decoded


def hotp(
    secret: str | bytes,
    counter: int,
    *,
    digits: int = DEFAULT_TOTP_DIGITS,
    algorithm: str = DEFAULT_TOTP_ALGORITHM,
) -> str:
    """Compute an RFC 4226 HOTP value."""

    if isinstance(counter, bool) or not isinstance(counter, int) or counter < 0:
        raise IdentityValidationError(
            "counter must be a non-negative integer",
            details={"field": "counter"},
        )
    if counter >= 2**64:
        raise IdentityValidationError(
            "counter must fit in 64 bits",
            details={"field": "counter"},
        )
    _, checked_digits, checked_algorithm, _ = _validate_totp_params(
        period=1,
        digits=digits,
        algorithm=algorithm,
    )
    if isinstance(secret, str):
        key = decode_totp_secret(secret)
    elif isinstance(secret, (bytes, bytearray)) and secret:
        key = bytes(secret)
    else:
        raise InvalidMfaSecretError(reason="invalid_key")
    digest = hmac.new(
        key,
        counter.to_bytes(8, "big"),
        getattr(hashlib, checked_algorithm),
    ).digest()
    offset = digest[-1] & 0x0F
    binary = (
        ((digest[offset] & 0x7F) << 24)
        | ((digest[offset + 1] & 0xFF) << 16)
        | ((digest[offset + 2] & 0xFF) << 8)
        | (digest[offset + 3] & 0xFF)
    )
    value = binary % (10**checked_digits)
    return f"{value:0{checked_digits}d}"


def totp_counter(
    at: datetime | int | float | None,
    period: int = DEFAULT_TOTP_PERIOD,
) -> int:
    """Return the TOTP time-step counter for *at*."""

    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise IdentityValidationError(
            "period must be a positive integer",
            details={"field": "period"},
        )
    if at is None:
        timestamp = utc_now().timestamp()
    elif isinstance(at, datetime):
        timestamp = ensure_utc(at, field_name="at").timestamp()
    elif isinstance(at, bool) or not isinstance(at, (int, float)):
        raise IdentityValidationError(
            "at must be a datetime, timestamp, or None",
            details={"field": "at"},
        )
    else:
        timestamp = float(at)
    if timestamp < 0:
        raise IdentityValidationError(
            "at must not be before the Unix epoch",
            details={"field": "at"},
        )
    return int(timestamp // period)


def totp_code(
    secret: str | bytes,
    at: datetime | int | float | None = None,
    *,
    period: int = DEFAULT_TOTP_PERIOD,
    digits: int = DEFAULT_TOTP_DIGITS,
    algorithm: str = DEFAULT_TOTP_ALGORITHM,
) -> str:
    """Compute an RFC 6238 TOTP code for *at*."""

    counter = totp_counter(at, period)
    return hotp(secret, counter, digits=digits, algorithm=algorithm)


def build_provisioning_uri(
    secret: str,
    account_name: str,
    *,
    issuer: str = "FlowForge",
    digits: int = DEFAULT_TOTP_DIGITS,
    period: int = DEFAULT_TOTP_PERIOD,
    algorithm: str = DEFAULT_TOTP_ALGORITHM,
) -> str:
    """Build an ``otpauth://totp`` provisioning URI."""

    _, checked_digits, checked_algorithm, _ = _validate_totp_params(
        period=period,
        digits=digits,
        algorithm=algorithm,
    )
    decoded = decode_totp_secret(secret)
    canonical_secret = base64.b32encode(decoded).decode("ascii").rstrip("=")
    if not isinstance(account_name, str) or not account_name.strip():
        raise IdentityValidationError(
            "account_name must be a non-empty string",
            details={"field": "account_name"},
        )
    if not isinstance(issuer, str) or not issuer.strip():
        raise IdentityValidationError(
            "issuer must be a non-empty string",
            details={"field": "issuer"},
        )
    issuer_text = issuer.strip()
    label = quote(f"{issuer_text}:{account_name.strip()}", safe="")
    query = urlencode(
        {
            "secret": canonical_secret,
            "issuer": issuer_text,
            "algorithm": checked_algorithm.upper(),
            "digits": checked_digits,
            "period": period,
        }
    )
    return f"otpauth://totp/{label}?{query}"


def normalize_backup_code(code: str) -> str:
    """Normalize a backup code by removing spaces/hyphens and upper-casing."""

    if not isinstance(code, str):
        raise IdentityValidationError(
            "backup code must be a string",
            details={"field": "code"},
        )
    normalized = "".join(
        char for char in code if not char.isspace() and char != "-"
    ).upper()
    if not normalized:
        raise IdentityValidationError(
            "backup code must not be empty",
            details={"field": "code"},
        )
    if any(char not in BACKUP_CODE_ALPHABET for char in normalized):
        raise IdentityValidationError(
            "backup code contains invalid characters",
            details={"field": "code", "reason": "invalid_characters"},
        )
    return normalized


def hash_backup_code(code: str) -> str:
    """Return the SHA-256 hex digest of a normalized backup code."""

    normalized = normalize_backup_code(code)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def generate_backup_codes(
    count: int = DEFAULT_BACKUP_CODE_COUNT,
    length: int = DEFAULT_BACKUP_CODE_LENGTH,
    *,
    random_bytes: Callable[[int], bytes] | None = None,
) -> list[str]:
    """Generate unique high-entropy recovery codes."""

    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100:
        raise IdentityValidationError(
            "count must be between 1 and 100",
            details={"field": "count"},
        )
    if isinstance(length, bool) or not isinstance(length, int) or not 4 <= length <= 64:
        raise IdentityValidationError(
            "length must be between 4 and 64",
            details={"field": "length"},
        )
    if random_bytes is not None and not callable(random_bytes):
        raise IdentityValidationError(
            "random_bytes must be callable",
            details={"field": "random_bytes"},
        )
    total = count * length
    raw = random_bytes(total) if random_bytes is not None else secrets.token_bytes(total)
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < total:
        raise IdentityValidationError(
            "random_bytes must return the requested number of bytes",
            details={"field": "random_bytes"},
        )
    raw_bytes = bytes(raw[:total])
    alphabet_size = len(BACKUP_CODE_ALPHABET)
    codes: list[str] = []
    seen: set[str] = set()
    for index in range(count):
        chunk = raw_bytes[index * length : (index + 1) * length]
        code = "".join(BACKUP_CODE_ALPHABET[byte % alphabet_size] for byte in chunk)
        if code in seen:
            raise IdentityValidationError(
                "randomness produced duplicate backup codes",
                details={"field": "random_bytes", "reason": "duplicate_codes"},
            )
        seen.add(code)
        codes.append(code)
    return codes


