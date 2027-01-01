"""Structured errors raised by the FlowForge feature flag subsystem."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError


def _safe_value(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


class FlagError(FlowForgeError):
    """Base class for feature flag validation, lookup, and evaluation failures."""

    code = "FEATURE_FLAG_ERROR"


class FlagValidationError(FlagError, ValueError):
    """Raised when feature flag input, definitions, or state are invalid."""

    code = "FEATURE_FLAG_VALIDATION_ERROR"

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
        merged = dict(details) if details is not None else {}
        if field is not None:
            merged.setdefault("field", field)
        if reason is not None:
            merged.setdefault("reason", reason)
        super().__init__(message, details=merged)


class InvalidFlagKeyError(FlagValidationError):
    """Raised when a flag key is not a lowercase slug with dots or dashes."""

    code = "INVALID_FLAG_KEY"

    def __init__(
        self,
        key: object,
        *,
        reason: str,
        message: str | None = None,
    ) -> None:
        self.key = key
        self.reason = reason
        text = message or f"Invalid flag key {key!r}: {reason}"
        super().__init__(
            text,
            field="key",
            reason=reason,
            details={
                "key": _safe_value(key),
                "value_type": type(key).__name__,
            },
        )


class UnknownFlagError(FlagError):
    """Raised when CRUD or lifecycle operations reference a missing flag."""

    code = "UNKNOWN_FLAG"

    def __init__(self, flag_key: str, *, operation: str = "resolve") -> None:
        self.flag_key = flag_key
        self.operation = operation
        super().__init__(
            f"Flag {flag_key!r} is unknown for {operation}",
            details={"flag_key": flag_key, "operation": operation},
        )


class DuplicateFlagError(FlagError):
    """Raised when a flag key is registered more than once."""

    code = "DUPLICATE_FLAG"

    def __init__(self, flag_key: str) -> None:
        self.flag_key = flag_key
        super().__init__(
            f"Flag {flag_key!r} already exists",
            details={"flag_key": flag_key},
        )


class InvalidVariantError(FlagValidationError):
    """Raised when a variant definition or reference is invalid."""

    code = "INVALID_FLAG_VARIANT"

    def __init__(
        self,
        variant_name: object | None = None,
        *,
        reason: str,
        field: str = "variants",
        message: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.variant_name = variant_name
        self.reason = reason
        payload = dict(details) if details is not None else {}
        if variant_name is not None:
            payload.setdefault("variant", _safe_value(variant_name))
        text = message or f"Invalid variant {variant_name!r}: {reason}"
        super().__init__(text, field=field, reason=reason, details=payload)


class InvalidRuleError(FlagValidationError):
    """Raised when a targeting rule has invalid fields, arity, or values."""

    code = "INVALID_FLAG_RULE"

    def __init__(
        self,
        message: str | None = None,
        *,
        reason: str = "invalid_rule",
        rule_index: int | None = None,
        field: str = "rules",
        attribute: object | None = None,
        operator: object | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.rule_index = rule_index
        self.reason = reason
        self.attribute = attribute
        self.operator = operator
        payload = dict(details) if details is not None else {}
        if rule_index is not None:
            payload.setdefault("rule_index", rule_index)
        if attribute is not None:
            payload.setdefault("attribute", _safe_value(attribute))
        if operator is not None:
            payload.setdefault("operator", str(operator))
        text = message or f"Invalid targeting rule: {reason}"
        if rule_index is not None:
            text = f"Invalid targeting rule at index {rule_index}: {reason}"
        super().__init__(text, field=field, reason=reason, details=payload)


class InvalidRolloutError(InvalidRuleError):
    """Raised when a rollout percentage, variant, or bucketing attribute is invalid."""

    code = "INVALID_FLAG_ROLLOUT"

    def __init__(
        self,
        message: str | None = None,
        *,
        reason: str = "invalid_rollout",
        field: str = "rollout",
        percentage: object | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.percentage = percentage
        payload = dict(details) if details is not None else {}
        if percentage is not None:
            payload.setdefault("percentage", _safe_value(percentage))
        super().__init__(
            message,
            reason=reason,
            field=field,
            details=payload,
        )


class EvaluationError(FlagError, RuntimeError):
    """Raised when runtime evaluation cannot safely be performed."""

    code = "FLAG_EVALUATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        flag_key: str | None = None,
        reason: str = "evaluation_failed",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.flag_key = flag_key
        self.reason = reason
        payload = dict(details) if details is not None else {}
        if flag_key is not None:
            payload.setdefault("flag_key", flag_key)
        payload.setdefault("reason", reason)
        super().__init__(message, details=payload)


class FlagStateError(FlagValidationError):
    """Raised when exported feature flag state is corrupt or incompatible."""

    code = "FLAG_STATE_ERROR"

    def __init__(
        self,
        message: str,
        *,
        reason: str = "invalid_state",
        field: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.reason = reason
        super().__init__(message, field=field, reason=reason, details=details)


StateImportError = FlagStateError
FlagEvaluationError = EvaluationError


__all__ = [
    "DuplicateFlagError",
    "EvaluationError",
    "FlagError",
    "FlagEvaluationError",
    "FlagStateError",
    "FlagValidationError",
    "InvalidFlagKeyError",
    "InvalidRolloutError",
    "InvalidRuleError",
    "InvalidVariantError",
    "StateImportError",
    "UnknownFlagError",
]
