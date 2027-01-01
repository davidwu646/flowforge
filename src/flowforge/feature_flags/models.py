"""Immutable value objects for feature flags, targeting, and evaluation."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .errors import (
    FlagValidationError,
    InvalidFlagKeyError,
    InvalidRolloutError,
    InvalidRuleError,
    InvalidVariantError,
)
from ._validation import (
    MAX_DESCRIPTION_LENGTH,
    MAX_FLAG_KEY_LENGTH,
    MAX_REGEX_PATTERN_LENGTH,
    MAX_RULE_ATTRIBUTE_LENGTH,
    MAX_SALT_LENGTH,
    MAX_TAGS,
    MAX_TAG_LENGTH,
    MAX_VARIANT_NAME_LENGTH,
    Operator,
    RuleOperator,
    TargetingOperator,
    coerce_operator,
    ensure_utc,
    is_json_scalar,
    parse_utc,
    utc_now,
    validate_attribute_path,
    validate_flag_key_text,
    validate_regex_pattern,
    validate_text,
    validate_variant_name,
    parse_semver,
)
from .results import EvaluationContext, EvaluationReason, EvaluationResult, Reason

_TAG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,63}$")


@dataclass(frozen=True, slots=True)
class FlagKey:
    """A validated lowercase feature flag key with dot or dash separators."""

    value: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", validate_flag_key_text(self.value))

    @classmethod
    def parse(cls, value: object) -> FlagKey:
        """Validate and construct a flag key from a raw value."""

        return cls(validate_flag_key_text(value))

    def __str__(self) -> str:
        return self.value


def validate_flag_key(value: object) -> str:
    """Validate a flag key or :class:`FlagKey` and return its string value."""

    if isinstance(value, FlagKey):
        return value.value
    return validate_flag_key_text(value)


def _coerce_scalar(value: object, *, field_name: str) -> object:
    if not is_json_scalar(value):
        raise FlagValidationError(
            f"{field_name} must be a JSON scalar",
            field=field_name,
            reason="non_scalar_value",
            details={"value_type": type(value).__name__},
        )
    return value


@dataclass(frozen=True, slots=True)
class Variant:
    """One named variant whose value is a JSON scalar."""

    name: str
    value: str | int | float | bool | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", validate_variant_name(self.name, field_name="Variant.name"))
        if not is_json_scalar(self.value):
            raise InvalidVariantError(
                self.name,
                reason="non_scalar_value",
                field="Variant.value",
                details={"value_type": type(self.value).__name__},
            )

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "value": self.value}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Variant:
        if not isinstance(raw, Mapping):
            raise InvalidVariantError(reason="not_a_mapping")
        unknown = sorted(set(raw) - {"name", "value"})
        if unknown:
            raise InvalidVariantError(
                reason="unknown_field",
                details={"unknown": unknown},
            )
        if "name" not in raw or "value" not in raw:
            raise InvalidVariantError(reason="missing_field")
        return cls(name=raw["name"], value=raw["value"])


@dataclass(frozen=True, slots=True)
class TargetingRule:
    """A single ordered targeting rule that serves a named variant."""

    attribute: str
    operator: RuleOperator | str
    values: tuple[Any, ...] = ()
    variant: str = ""

    def __post_init__(self) -> None:
        attribute = validate_attribute_path(self.attribute, field_name="TargetingRule.attribute")
        operator = coerce_operator(self.operator)
        if isinstance(self.values, (str, bytes, bytearray)) or not isinstance(self.values, Iterable):
            raise InvalidRuleError(
                "rule values must be an iterable",
                reason="invalid_values",
                attribute=attribute,
                operator=operator,
            )
        values = tuple(self.values)
        for index, value in enumerate(values):
            try:
                _coerce_scalar(value, field_name=f"rules.values[{index}]")
            except FlagValidationError as exc:
                raise InvalidRuleError(
                    str(exc),
                    reason="non_scalar_value",
                    attribute=attribute,
                    operator=operator,
                    details={"value_index": index, "value_type": type(value).__name__},
                ) from exc
        if operator is RuleOperator.EXISTS:
            if len(values) > 1 or (values and not isinstance(values[0], bool)):
                raise InvalidRuleError(
                    "EXISTS accepts zero values or one boolean",
                    reason="invalid_arity",
                    attribute=attribute,
                    operator=operator,
                )
        elif operator in (RuleOperator.IN, RuleOperator.NOT_IN):
            if not values:
                raise InvalidRuleError(
                    f"{operator.value.upper()} requires at least one value",
                    reason="invalid_arity",
                    attribute=attribute,
                    operator=operator,
                )
        elif len(values) != 1:
            raise InvalidRuleError(
                f"{operator.value.upper()} requires exactly one value",
                reason="invalid_arity",
                attribute=attribute,
                operator=operator,
                details={"value_count": len(values)},
            )
        if operator is RuleOperator.REGEX:
            validate_regex_pattern(values[0])
        if operator is RuleOperator.SEMVER_GTE:
            try:
                parse_semver(values[0])
            except InvalidRuleError as exc:
                raise InvalidRuleError(
                    "SEMVER_GTE requires a semantic version string",
                    reason="invalid_semver",
                    attribute=attribute,
                    operator=operator,
                    details={"value": values[0]},
                ) from exc
        variant = validate_variant_name(self.variant, field_name="TargetingRule.variant")
        object.__setattr__(self, "attribute", attribute)
        object.__setattr__(self, "operator", operator)
        object.__setattr__(self, "values", values)
        object.__setattr__(self, "variant", variant)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attribute": self.attribute,
            "operator": self.operator.value,
            "values": list(self.values),
            "variant": self.variant,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TargetingRule:
        if not isinstance(raw, Mapping):
            raise InvalidRuleError("rule must be a mapping", reason="not_a_mapping")
        allowed = {"attribute", "operator", "values", "variant"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise InvalidRuleError(
                "rule contains unknown fields",
                reason="unknown_field",
                details={"unknown": unknown},
            )
        values = raw.get("values", ())
        if not isinstance(values, (list, tuple)):
            raise InvalidRuleError("rule values must be a list", reason="invalid_values")
        try:
            return cls(
                attribute=raw.get("attribute"),  # type: ignore[arg-type]
                operator=raw.get("operator"),  # type: ignore[arg-type]
                values=tuple(values),
                variant=raw.get("variant"),  # type: ignore[arg-type]
            )
        except FlagValidationError:
            raise
        except Exception as exc:
            raise InvalidRuleError(f"Invalid rule: {exc}", reason="invalid_rule") from exc


@dataclass(frozen=True, slots=True)
class Rollout:
    """A percentage rollout serving one variant to bucketed subjects."""

    percentage: float | int
    variant: str
    attribute: str = "user_id"
    salt: str = ""

    def __post_init__(self) -> None:
        percentage = self.percentage
        if (
            isinstance(percentage, bool)
            or not isinstance(percentage, (int, float))
            or not math.isfinite(percentage)
            or not 0 <= percentage <= 100
        ):
            raise InvalidRolloutError(
                "rollout percentage must be a finite number between 0 and 100",
                reason="percentage_out_of_bounds",
                percentage=percentage,
            )
        attribute = validate_attribute_path(self.attribute, field_name="Rollout.attribute")
        if isinstance(self.salt, str):
            salt = validate_text(
                self.salt,
                field_name="Rollout.salt",
                max_length=MAX_SALT_LENGTH,
                allow_empty=True,
            )
        else:
            raise InvalidRolloutError(
                "Rollout.salt must be a string",
                reason="invalid_salt",
            )
        try:
            variant = validate_variant_name(self.variant, field_name="Rollout.variant")
        except InvalidVariantError as exc:
            raise InvalidRolloutError(
                str(exc),
                reason="invalid_variant",
                field="rollout",
                details=dict(exc.details),
            ) from exc
        object.__setattr__(self, "percentage", float(percentage))
        object.__setattr__(self, "variant", variant)
        object.__setattr__(self, "attribute", attribute)
        object.__setattr__(self, "salt", salt)

    @property
    def bucketing_attribute(self) -> str:
        """Alias exposing the attribute used for rollout bucketing."""

        return self.attribute

    def to_dict(self) -> dict[str, Any]:
        return {
            "percentage": self.percentage,
            "variant": self.variant,
            "attribute": self.attribute,
            "salt": self.salt,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Rollout:
        if not isinstance(raw, Mapping):
            raise InvalidRolloutError("rollout must be a mapping", reason="not_a_mapping")
        allowed = {"percentage", "variant", "attribute", "bucketing_attribute", "salt"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise InvalidRolloutError(
                "rollout contains unknown fields",
                reason="unknown_field",
                details={"unknown": unknown},
            )
        attribute = raw.get("attribute", raw.get("bucketing_attribute", "user_id"))
        return cls(
            percentage=raw.get("percentage"),  # type: ignore[arg-type]
            variant=raw.get("variant"),  # type: ignore[arg-type]
            attribute=attribute,  # type: ignore[arg-type]
            salt=raw.get("salt", ""),  # type: ignore[arg-type]
        )


def _coerce_sequence(value: object, *, field_name: str) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Iterable):
        raise FlagValidationError(
            f"{field_name} must be an iterable",
            field=field_name,
            reason="invalid_type",
        )
    return tuple(value)


@dataclass(frozen=True, slots=True)
class Flag:
    """An immutable feature flag definition with variants, rules, and rollout."""

    key: str
    description: str = ""
    variants: tuple[Variant, ...] = ()
    default_variant: str = ""
    rules: tuple[TargetingRule, ...] = ()
    rollout: Rollout | None = None
    enabled: bool = True
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    tags: tuple[str, ...] = ()
    salt: str = ""

    def __post_init__(self) -> None:
        key = validate_flag_key(self.key)
        description = validate_text(
            self.description,
            field_name="Flag.description",
            max_length=MAX_DESCRIPTION_LENGTH,
            allow_empty=True,
        )
        raw_variants = _coerce_sequence(self.variants, field_name="Flag.variants")
        if not raw_variants:
            raise InvalidVariantError(
                reason="empty_variants",
                message="Flag must define at least one variant",
            )
        variants: list[Variant] = []
        names: set[str] = set()
        for index, variant in enumerate(raw_variants):
            if not isinstance(variant, Variant):
                raise InvalidVariantError(
                    variant,
                    reason="invalid_type",
                    details={"index": index},
                )
            if variant.name in names:
                raise InvalidVariantError(
                    variant.name,
                    reason="duplicate_variant",
                    details={"index": index},
                )
            names.add(variant.name)
            variants.append(variant)
        default_variant = validate_variant_name(
            self.default_variant,
            field_name="Flag.default_variant",
        )
        if default_variant not in names:
            raise InvalidVariantError(
                default_variant,
                reason="unknown_default_variant",
                field="default_variant",
            )
        raw_rules = _coerce_sequence(self.rules, field_name="Flag.rules")
        rules: list[TargetingRule] = []
        for index, rule in enumerate(raw_rules):
            if not isinstance(rule, TargetingRule):
                raise InvalidRuleError(
                    rule_index=index,
                    reason="invalid_type",
                    details={"value_type": type(rule).__name__},
                )
            if rule.variant not in names:
                raise InvalidRuleError(
                    rule_index=index,
                    reason="unknown_rule_variant",
                    attribute=rule.attribute,
                    operator=rule.operator,
                    details={"variant": rule.variant},
                )
            rules.append(rule)
        rollout = self.rollout
        if rollout is not None:
            if not isinstance(rollout, Rollout):
                raise InvalidRolloutError(
                    "Flag.rollout must be a Rollout or None",
                    reason="invalid_type",
                )
            if rollout.variant not in names:
                raise InvalidRolloutError(
                    f"Rollout references unknown variant {rollout.variant!r}",
                    reason="unknown_rollout_variant",
                    details={"variant": rollout.variant},
                )
        if not isinstance(self.enabled, bool):
            raise FlagValidationError(
                "Flag.enabled must be a boolean",
                field="enabled",
                reason="invalid_boolean",
            )
        created_at = ensure_utc(self.created_at, field_name="Flag.created_at")
        updated_at = ensure_utc(self.updated_at, field_name="Flag.updated_at")
        raw_tags = _coerce_sequence(self.tags, field_name="Flag.tags")
        if len(raw_tags) > MAX_TAGS:
            raise FlagValidationError(
                f"Flag may have at most {MAX_TAGS} tags",
                field="tags",
                reason="too_many_tags",
            )
        tags: list[str] = []
        for tag in raw_tags:
            if not isinstance(tag, str) or _TAG_PATTERN.fullmatch(tag) is None:
                raise FlagValidationError(
                    f"Invalid flag tag {tag!r}",
                    field="tags",
                    reason="invalid_tag",
                )
            if tag not in tags:
                tags.append(tag)
        salt = validate_text(
            self.salt,
            field_name="Flag.salt",
            max_length=MAX_SALT_LENGTH,
            allow_empty=True,
        )
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "variants", tuple(variants))
        object.__setattr__(self, "default_variant", default_variant)
        object.__setattr__(self, "rules", tuple(rules))
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)
        object.__setattr__(self, "tags", tuple(tags))
        object.__setattr__(self, "salt", salt)

    def variant(self, name: str) -> Variant:
        """Return the named variant or raise :class:`InvalidVariantError`."""

        for variant in self.variants:
            if variant.name == name:
                return variant
        raise InvalidVariantError(name, reason="unknown_variant")

    @property
    def default(self) -> Variant:
        """Return the default variant."""

        return self.variant(self.default_variant)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "description": self.description,
            "variants": [variant.to_dict() for variant in self.variants],
            "default_variant": self.default_variant,
            "rules": [rule.to_dict() for rule in self.rules],
            "rollout": None if self.rollout is None else self.rollout.to_dict(),
            "enabled": self.enabled,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "tags": list(self.tags),
            "salt": self.salt,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Flag:
        if not isinstance(raw, Mapping):
            raise FlagValidationError("flag must be a mapping", field="flag")
        allowed = {
            "key", "description", "variants", "default_variant", "rules", "rollout",
            "enabled", "created_at", "updated_at", "tags", "salt",
        }
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise FlagValidationError(
                f"Unknown flag field {unknown[0]!r}",
                field="flag",
                reason="unknown_field",
                details={"unknown": unknown},
            )
        raw_variants = raw.get("variants")
        raw_rules = raw.get("rules", [])
        raw_rollout = raw.get("rollout")
        raw_tags = raw.get("tags", [])
        if not isinstance(raw_variants, list):
            raise InvalidVariantError(reason="invalid_variants", message="variants must be a list")
        if not isinstance(raw_rules, list):
            raise InvalidRuleError("rules must be a list", reason="invalid_rules")
        if not isinstance(raw_tags, list):
            raise FlagValidationError("tags must be a list", field="tags", reason="invalid_type")
        if raw_rollout is not None and not isinstance(raw_rollout, Mapping):
            raise InvalidRolloutError("rollout must be an object or null", reason="invalid_type")
        variants = tuple(Variant.from_dict(item) for item in raw_variants)
        rules = tuple(TargetingRule.from_dict(item) for item in raw_rules)
        rollout = None if raw_rollout is None else Rollout.from_dict(raw_rollout)
        created_at = parse_utc(raw.get("created_at"), field_name="created_at")
        updated_at = parse_utc(raw.get("updated_at"), field_name="updated_at")
        return cls(
            key=raw.get("key"),  # type: ignore[arg-type]
            description=raw.get("description", ""),  # type: ignore[arg-type]
            variants=variants,
            default_variant=raw.get("default_variant"),  # type: ignore[arg-type]
            rules=rules,
            rollout=rollout,
            enabled=raw.get("enabled", True),  # type: ignore[arg-type]
            created_at=created_at,
            updated_at=updated_at,
            tags=tuple(raw_tags),
            salt=raw.get("salt", ""),  # type: ignore[arg-type]
        )


__all__ = [
    "MAX_DESCRIPTION_LENGTH",
    "MAX_FLAG_KEY_LENGTH",
    "MAX_REGEX_PATTERN_LENGTH",
    "MAX_SALT_LENGTH",
    "MAX_TAGS",
    "MAX_TAG_LENGTH",
    "MAX_VARIANT_NAME_LENGTH",
    "EvaluationContext",
    "EvaluationReason",
    "EvaluationResult",
    "Flag",
    "FlagKey",
    "Operator",
    "Reason",
    "Rollout",
    "RuleOperator",
    "TargetingOperator",
    "TargetingRule",
    "Variant",
    "coerce_operator",
    "ensure_utc",
    "is_json_scalar",
    "parse_utc",
    "utc_now",
    "validate_attribute_path",
    "validate_flag_key",
    "validate_regex_pattern",
    "validate_variant_name",
]
