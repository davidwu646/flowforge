"""Shared validation helpers for feature flag models and evaluation."""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from .errors import (
    FlagValidationError,
    InvalidFlagKeyError,
    InvalidRuleError,
    InvalidVariantError,
)

MAX_FLAG_KEY_LENGTH = 128
MAX_VARIANT_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 2_000
MAX_RULE_ATTRIBUTE_LENGTH = 256
MAX_REGEX_PATTERN_LENGTH = 256
MAX_TAGS = 32
MAX_TAG_LENGTH = 64
MAX_SALT_LENGTH = 256

_FLAG_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*$")
_VARIANT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_ATTRIBUTE_PATTERN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*$"
)
_CONTROL_CHARACTERS = frozenset(chr(code) for code in range(32)) | {"\x7f"}
_SEMVER_PATTERN = re.compile(
    r"^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_NESTED_QUANTIFIER_PATTERN = re.compile(
    r"\+\+|\*\*|\{\d+(?:,\d*)?\}\s*[+*{]"
)
_ALTERNATION_QUANTIFIER_PATTERN = re.compile(
    r"\([^()]*\|[^()]*\)\s*[+*{]"
)
_QUANTIFIED_GROUP_PATTERN = re.compile(r"\([^()]*\)\s*[+*]")
_REPEATED_WILDCARD_PATTERN = re.compile(r"(?:\.\*|\.\+)(?:[^)]*?(?:\.\*|\.\+)){2,}")
_BACKREFERENCE_PATTERN = re.compile(r"\\[1-9]")


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def ensure_utc(value: object, *, field_name: str) -> datetime:
    """Validate a datetime and normalize it to timezone-aware UTC."""

    if not isinstance(value, datetime):
        raise FlagValidationError(
            f"{field_name} must be a datetime",
            field=field_name,
            reason="invalid_datetime",
            details={"value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def parse_utc(value: object, *, field_name: str) -> datetime:
    """Parse an ISO-8601 timestamp string into timezone-aware UTC."""

    if not isinstance(value, str) or not value:
        raise FlagValidationError(
            f"{field_name} must be an ISO-8601 timestamp",
            field=field_name,
            reason="invalid_datetime",
        )
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise FlagValidationError(
            f"{field_name} must be an ISO-8601 timestamp",
            field=field_name,
            reason="invalid_datetime",
        ) from exc
    return ensure_utc(parsed, field_name=field_name)


def validate_text(
    value: object,
    *,
    field_name: str,
    max_length: int,
    allow_empty: bool = False,
) -> str:
    """Validate a bounded text field without control characters."""

    if not isinstance(value, str):
        raise FlagValidationError(
            f"{field_name} must be a string",
            field=field_name,
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    if not allow_empty and not value.strip():
        raise FlagValidationError(
            f"{field_name} must not be empty",
            field=field_name,
            reason="empty_value",
        )
    if len(value) > max_length:
        raise FlagValidationError(
            f"{field_name} exceeds {max_length} characters",
            field=field_name,
            reason="too_long",
            details={"max_length": max_length, "length": len(value)},
        )
    if any(character in _CONTROL_CHARACTERS for character in value):
        raise FlagValidationError(
            f"{field_name} must not contain control characters",
            field=field_name,
            reason="control_characters",
        )
    return value


def validate_flag_key_text(value: object) -> str:
    """Validate a raw feature flag key string."""

    if not isinstance(value, str):
        raise InvalidFlagKeyError(value, reason="not_a_string")
    if not value:
        raise InvalidFlagKeyError(value, reason="empty")
    if value != value.strip():
        raise InvalidFlagKeyError(value, reason="whitespace")
    if len(value) > MAX_FLAG_KEY_LENGTH:
        raise InvalidFlagKeyError(value, reason="too_long")
    if value.lower() != value:
        raise InvalidFlagKeyError(value, reason="must_be_lowercase")
    if _FLAG_KEY_PATTERN.fullmatch(value) is None:
        raise InvalidFlagKeyError(value, reason="invalid_format")
    return value


def validate_variant_name(value: object, *, field_name: str = "variant") -> str:
    """Validate a variant name used as a stable identifier."""

    if not isinstance(value, str):
        raise InvalidVariantError(
            value, reason="not_a_string", field=field_name,
            message=f"{field_name} must be a string",
        )
    if not value:
        raise InvalidVariantError(
            value, reason="empty", field=field_name,
            message=f"{field_name} must not be empty",
        )
    if len(value) > MAX_VARIANT_NAME_LENGTH:
        raise InvalidVariantError(
            value, reason="too_long", field=field_name,
            message=f"{field_name} exceeds {MAX_VARIANT_NAME_LENGTH} characters",
        )
    if _VARIANT_NAME_PATTERN.fullmatch(value) is None:
        raise InvalidVariantError(
            value, reason="invalid_format", field=field_name,
            message=f"Invalid {field_name} {value!r}",
        )
    return value


def validate_attribute_path(value: object, *, field_name: str = "attribute") -> str:
    """Validate a simple dotted attribute path."""

    if not isinstance(value, str):
        raise FlagValidationError(
            f"{field_name} must be a string",
            field=field_name,
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    if not value:
        raise FlagValidationError(
            f"{field_name} must not be empty", field=field_name, reason="empty_value",
        )
    if len(value) > MAX_RULE_ATTRIBUTE_LENGTH:
        raise FlagValidationError(
            f"{field_name} exceeds {MAX_RULE_ATTRIBUTE_LENGTH} characters",
            field=field_name, reason="too_long",
        )
    if _ATTRIBUTE_PATTERN.fullmatch(value) is None:
        raise FlagValidationError(
            f"Invalid {field_name} {value!r}", field=field_name, reason="invalid_attribute",
        )
    return value


def is_json_scalar(value: object) -> bool:
    """Return whether *value* is a JSON scalar, excluding non-finite floats."""

    if value is None or isinstance(value, (str, bool, int)):
        return True
    return isinstance(value, float) and math.isfinite(value)


def validate_regex_pattern(pattern: object) -> str:
    """Validate a regex string and reject heuristic catastrophic patterns."""

    import re

    if not isinstance(pattern, str):
        raise InvalidRuleError("REGEX rule value must be a string", reason="regex_not_string")
    if not pattern:
        raise InvalidRuleError("REGEX rule value must not be empty", reason="invalid_regex")
    if len(pattern) > MAX_REGEX_PATTERN_LENGTH:
        raise InvalidRuleError(
            f"REGEX pattern exceeds {MAX_REGEX_PATTERN_LENGTH} characters",
            reason="regex_too_long",
            details={"length": len(pattern), "max_length": MAX_REGEX_PATTERN_LENGTH},
        )
    if (
        _NESTED_QUANTIFIER_PATTERN.search(pattern)
        or _ALTERNATION_QUANTIFIER_PATTERN.search(pattern)
        or _QUANTIFIED_GROUP_PATTERN.search(pattern)
        or _REPEATED_WILDCARD_PATTERN.search(pattern)
        or _BACKREFERENCE_PATTERN.search(pattern)
    ):
        raise InvalidRuleError(
            "REGEX pattern contains a potentially catastrophic construct",
            reason="unsafe_regex",
            details={"pattern": pattern},
        )
    try:
        re.compile(pattern)
    except re.error as exc:
        raise InvalidRuleError(
            f"REGEX pattern is invalid: {exc}", reason="invalid_regex",
            details={"pattern": pattern},
        ) from exc
    return pattern


class RuleOperator(StrEnum):
    """Comparison operators supported by targeting rules."""

    EQ = "eq"
    NEQ = "neq"
    IN = "in"
    NOT_IN = "not_in"
    CONTAINS = "contains"
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    EXISTS = "exists"
    REGEX = "regex"
    SEMVER_GTE = "semver_gte"


TargetingOperator = RuleOperator
Operator = RuleOperator


def coerce_operator(value: object) -> RuleOperator:
    """Validate and coerce a targeting operator."""

    if isinstance(value, RuleOperator):
        return value
    if not isinstance(value, str):
        raise InvalidRuleError(
            "operator must be a string or RuleOperator",
            reason="invalid_operator", operator=value,
        )
    normalized = value.strip().lower().replace("-", "_")
    try:
        return RuleOperator(normalized)
    except ValueError as exc:
        raise InvalidRuleError(
            f"Unknown targeting operator {value!r}", reason="invalid_operator",
            operator=value, details={"allowed": tuple(item.value for item in RuleOperator)},
        ) from exc


def parse_semver(value: object) -> tuple[int, int, int, tuple[tuple[int, int | str], ...]]:
    """Parse a SemVer 2.0.0 string; build metadata is ignored for ordering."""

    if not isinstance(value, str):
        raise InvalidRuleError("semantic version must be a string", reason="invalid_semver")
    match = _SEMVER_PATTERN.fullmatch(value)
    if match is None:
        raise InvalidRuleError(
            f"Invalid semantic version {value!r}", reason="invalid_semver",
            details={"value": value},
        )
    major, minor, patch = (int(match.group(index)) for index in (1, 2, 3))
    prerelease_text = match.group(4)
    prerelease: list[tuple[int, int | str]] = []
    if prerelease_text is not None:
        for identifier in prerelease_text.split("."):
            if identifier.isdigit():
                if len(identifier) > 1 and identifier.startswith("0"):
                    raise InvalidRuleError(
                        f"Invalid semantic version {value!r}", reason="invalid_semver",
                        details={"value": value},
                    )
                prerelease.append((0, int(identifier)))
            else:
                prerelease.append((1, identifier))
    return major, minor, patch, tuple(prerelease)


def compare_semver(left: object, right: object) -> int:
    """Compare two semantic versions, returning -1, 0, or 1."""

    left_major, left_minor, left_patch, left_pre = parse_semver(left)
    right_major, right_minor, right_patch, right_pre = parse_semver(right)
    core_left = (left_major, left_minor, left_patch)
    core_right = (right_major, right_minor, right_patch)
    if core_left != core_right:
        return -1 if core_left < core_right else 1
    if not left_pre and not right_pre:
        return 0
    if not left_pre:
        return 1
    if not right_pre:
        return -1
    for left_item, right_item in zip(left_pre, right_pre):
        if left_item == right_item:
            continue
        left_kind, left_value = left_item
        right_kind, right_value = right_item
        if left_kind != right_kind:
            return -1 if left_kind < right_kind else 1
        return -1 if left_value < right_value else 1
    if len(left_pre) == len(right_pre):
        return 0
    return -1 if len(left_pre) < len(right_pre) else 1


__all__ = [
    "MAX_DESCRIPTION_LENGTH",
    "MAX_FLAG_KEY_LENGTH",
    "MAX_REGEX_PATTERN_LENGTH",
    "MAX_RULE_ATTRIBUTE_LENGTH",
    "MAX_SALT_LENGTH",
    "MAX_TAGS",
    "MAX_TAG_LENGTH",
    "MAX_VARIANT_NAME_LENGTH",
    "Operator",
    "RuleOperator",
    "TargetingOperator",
    "coerce_operator",
    "compare_semver",
    "ensure_utc",
    "is_json_scalar",
    "parse_semver",
    "parse_utc",
    "utc_now",
    "validate_attribute_path",
    "validate_flag_key_text",
    "validate_regex_pattern",
    "validate_text",
    "validate_variant_name",
]
