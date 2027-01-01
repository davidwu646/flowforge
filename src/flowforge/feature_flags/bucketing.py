"""Deterministic SHA-256 bucketing for percentage rollouts."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable
from typing import Any

from .errors import InvalidRolloutError
from .models import MAX_SALT_LENGTH, validate_flag_key

BUCKET_COUNT = 10_000
MAX_BUCKET = BUCKET_COUNT - 1
_DEFAULT_PARTS = 10
_DEFAULT_TOLERANCE = 0.20


def _bucket_text(value: object) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise InvalidRolloutError(
            "Bucketing value must be JSON serializable",
            reason="invalid_bucketing_value",
            details={"value_type": type(value).__name__},
        ) from exc


def _validate_salt(salt: object) -> str:
    if not isinstance(salt, str):
        raise InvalidRolloutError(
            "salt must be a string",
            reason="invalid_salt",
            details={"value_type": type(salt).__name__},
        )
    if len(salt) > MAX_SALT_LENGTH:
        raise InvalidRolloutError(
            f"salt exceeds {MAX_SALT_LENGTH} characters",
            reason="salt_too_long",
        )
    return salt


def validate_percentage(percentage: object) -> float:
    """Validate a rollout percentage in the inclusive range 0..100."""

    if (
        isinstance(percentage, bool)
        or not isinstance(percentage, (int, float))
        or not math.isfinite(percentage)
        or not 0 <= percentage <= 100
    ):
        raise InvalidRolloutError(
            "percentage must be a finite number between 0 and 100",
            reason="percentage_out_of_bounds",
            percentage=percentage,
        )
    return float(percentage)


def rollout_threshold(percentage: float | int) -> int:
    """Return the exclusive bucket threshold for *percentage*.

    A percentage of 50 maps to a threshold of 5000, so buckets 0..4999 are in
    the rollout and bucket 5000 is not.
    """

    normalized = validate_percentage(percentage)
    return int(normalized * (BUCKET_COUNT / 100))


def bucket_for(
    flag_key: str,
    value: object,
    *,
    salt: str = "",
) -> int:
    """Return a stable bucket in 0..9999 for a flag key and bucketing value.

    The SHA-256 payload uses length-prefixed components so key, salt, and value
    boundaries cannot collide. The result is stable across processes and Python
    versions because it does not depend on ``hash()``.
    """

    key = validate_flag_key(flag_key)
    normalized_salt = _validate_salt(salt)
    text = _bucket_text(value)
    payload = (
        f"{len(key)}:{key}|{len(normalized_salt)}:{normalized_salt}|"
        f"{len(text)}:{text}"
    ).encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    return int.from_bytes(digest[:8], "big") % BUCKET_COUNT


def bucket_in_rollout(bucket: int, percentage: float | int) -> bool:
    """Return whether an explicit 0..9999 bucket falls inside a rollout."""

    if isinstance(bucket, bool) or not isinstance(bucket, int) or not 0 <= bucket <= MAX_BUCKET:
        raise InvalidRolloutError(
            "bucket must be an integer between 0 and 9999",
            reason="invalid_bucket",
            details={"bucket": bucket},
        )
    return bucket < rollout_threshold(percentage)


def in_rollout(
    percentage: float | int,
    *,
    flag_key: str,
    value: object,
    salt: str = "",
) -> bool:
    """Return whether *value* is inside the rollout for *flag_key*."""

    return bucket_in_rollout(bucket_for(flag_key, value, salt=salt), percentage)


def effective_salt(flag_salt: str = "", rollout_salt: str = "") -> str:
    """Combine a flag-level salt and a rollout-level salt deterministically."""

    flag_part = _validate_salt(flag_salt)
    rollout_part = _validate_salt(rollout_salt)
    if not flag_part:
        return rollout_part
    if not rollout_part:
        return flag_part
    combined = f"{len(flag_part)}:{flag_part}|{len(rollout_part)}:{rollout_part}"
    if len(combined) > MAX_SALT_LENGTH:
        raise InvalidRolloutError(
            "combined flag and rollout salt exceeds maximum length",
            reason="salt_too_long",
        )
    return combined


def bucket_distribution(
    flag_key: str,
    values: Iterable[object],
    *,
    salt: str = "",
    parts: int = _DEFAULT_PARTS,
) -> tuple[int, ...]:
    """Count buckets for *values* split into equal-width ranges."""

    if isinstance(parts, bool) or not isinstance(parts, int) or not 1 <= parts <= BUCKET_COUNT:
        raise InvalidRolloutError(
            "parts must be an integer between 1 and 10000",
            reason="invalid_distribution_parts",
        )
    if BUCKET_COUNT % parts != 0:
        raise InvalidRolloutError(
            "parts must evenly divide 10000",
            reason="invalid_distribution_parts",
        )
    width = BUCKET_COUNT // parts
    counts = [0] * parts
    try:
        iterator = iter(values)
    except TypeError as exc:
        raise InvalidRolloutError(
            "values must be iterable",
            reason="invalid_distribution_values",
        ) from exc
    for value in iterator:
        bucket = bucket_for(flag_key, value, salt=salt)
        counts[bucket // width] += 1
    return tuple(counts)


def check_distribution(
    flag_key: str,
    values: Iterable[object],
    *,
    salt: str = "",
    parts: int = _DEFAULT_PARTS,
    tolerance: float = _DEFAULT_TOLERANCE,
) -> bool:
    """Return whether bucket counts are within relative *tolerance* of uniform."""

    if (
        isinstance(tolerance, bool)
        or not isinstance(tolerance, (int, float))
        or not math.isfinite(tolerance)
        or tolerance < 0
    ):
        raise InvalidRolloutError(
            "tolerance must be a non-negative finite number",
            reason="invalid_tolerance",
        )
    counts = bucket_distribution(flag_key, values, salt=salt, parts=parts)
    total = sum(counts)
    if total == 0:
        return True
    expected = total / parts
    return all(abs(count - expected) <= expected * tolerance for count in counts)


def distribution_sanity(
    flag_key: str,
    values: Iterable[object],
    *,
    salt: str = "",
    parts: int = _DEFAULT_PARTS,
    tolerance: float = _DEFAULT_TOLERANCE,
) -> dict[str, Any]:
    """Return distribution counts and whether they pass the sanity tolerance."""

    materialized = tuple(values)
    counts = bucket_distribution(flag_key, materialized, salt=salt, parts=parts)
    passed = check_distribution(
        flag_key,
        materialized,
        salt=salt,
        parts=parts,
        tolerance=tolerance,
    )
    return {
        "flag_key": flag_key,
        "salt": salt,
        "parts": parts,
        "counts": counts,
        "within_tolerance": passed,
    }


__all__ = [
    "BUCKET_COUNT",
    "MAX_BUCKET",
    "bucket_distribution",
    "bucket_for",
    "bucket_in_rollout",
    "check_distribution",
    "distribution_sanity",
    "effective_salt",
    "in_rollout",
    "rollout_threshold",
    "validate_percentage",
]
