"""Immutable evaluation context and result models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from ._validation import is_json_scalar, validate_flag_key_text, validate_text, validate_variant_name
from .errors import FlagValidationError


def _freeze_attribute(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze_attribute(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_attribute(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_attribute(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class EvaluationContext:
    """Immutable attributes and subject identifiers used during evaluation."""

    attributes: Mapping[str, Any] = field(default_factory=dict)
    tenant_id: str | None = None
    user_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.attributes, Mapping):
            raise FlagValidationError(
                "attributes must be a mapping",
                field="attributes",
                reason="invalid_type",
                details={"value_type": type(self.attributes).__name__},
            )
        normalized_attributes: dict[str, Any] = {}
        for key, value in self.attributes.items():
            if not isinstance(key, str):
                raise FlagValidationError(
                    "attribute keys must be strings",
                    field="attributes",
                    reason="invalid_key",
                    details={"key_type": type(key).__name__},
                )
            normalized_attributes[key] = _freeze_attribute(value)
        for field_name, value in (("tenant_id", self.tenant_id), ("user_id", self.user_id)):
            if value is not None:
                validate_text(value, field_name=field_name, max_length=256, allow_empty=True)
        object.__setattr__(self, "attributes", MappingProxyType(normalized_attributes))

    def to_dict(self) -> dict[str, Any]:
        def thaw(value: Any) -> Any:
            if isinstance(value, Mapping):
                return {key: thaw(item) for key, item in value.items()}
            if isinstance(value, tuple):
                return [thaw(item) for item in value]
            if isinstance(value, frozenset):
                return [thaw(item) for item in sorted(value, key=repr)]
            return value

        return {
            "attributes": thaw(self.attributes),
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
        }


class EvaluationReason(StrEnum):
    """Why an evaluation returned a particular variant."""

    DEFAULT = "default"
    RULE_MATCH = "rule_match"
    ROLLOUT = "rollout"
    FLAG_DISABLED = "flag_disabled"
    FLAG_NOT_FOUND = "flag_not_found"


Reason = EvaluationReason


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    """The immutable outcome of evaluating one flag for one context."""

    flag_key: str
    variant: str | None
    value: str | int | float | bool | None
    reason: EvaluationReason
    rule_index: int | None = None
    bucket: int | None = None

    def __post_init__(self) -> None:
        key = validate_flag_key_text(self.flag_key)
        if not isinstance(self.reason, EvaluationReason):
            try:
                reason = EvaluationReason(self.reason)
            except (TypeError, ValueError) as exc:
                raise FlagValidationError(
                    f"Invalid evaluation reason {self.reason!r}",
                    field="reason",
                    reason="invalid_reason",
                ) from exc
            object.__setattr__(self, "reason", reason)
        if self.variant is not None:
            validate_variant_name(self.variant, field_name="EvaluationResult.variant")
        if not is_json_scalar(self.value):
            raise FlagValidationError(
                "EvaluationResult.value must be a JSON scalar",
                field="value",
                reason="non_scalar_value",
            )
        if self.rule_index is not None and (
            isinstance(self.rule_index, bool)
            or not isinstance(self.rule_index, int)
            or self.rule_index < 0
        ):
            raise FlagValidationError(
                "rule_index must be a non-negative integer or None",
                field="rule_index",
                reason="invalid_rule_index",
            )
        if self.bucket is not None and (
            isinstance(self.bucket, bool)
            or not isinstance(self.bucket, int)
            or not 0 <= self.bucket <= 9999
        ):
            raise FlagValidationError(
                "bucket must be an integer between 0 and 9999 or None",
                field="bucket",
                reason="invalid_bucket",
            )
        object.__setattr__(self, "flag_key", key)

    @classmethod
    def not_found(cls, flag_key: str) -> EvaluationResult:
        """Build a result describing a missing flag."""

        return cls(
            flag_key=flag_key,
            variant=None,
            value=None,
            reason=EvaluationReason.FLAG_NOT_FOUND,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "flag_key": self.flag_key,
            "variant": self.variant,
            "value": self.value,
            "reason": self.reason.value,
            "rule_index": self.rule_index,
            "bucket": self.bucket,
        }


__all__ = [
    "EvaluationContext",
    "EvaluationReason",
    "EvaluationResult",
    "Reason",
]
