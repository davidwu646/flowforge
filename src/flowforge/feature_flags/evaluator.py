"""Feature flag evaluation with ordered rules, coercion, and rollouts."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

from .bucketing import bucket_for, effective_salt, in_rollout
from .errors import (
    EvaluationError,
    FlagValidationError,
    InvalidRuleError,
)
from .models import (
    EvaluationContext,
    EvaluationReason,
    EvaluationResult,
    Flag,
    RuleOperator,
    TargetingRule,
    Variant,
)
from ._validation import compare_semver, is_json_scalar, parse_semver

_MISSING = object()
_MAX_REGEX_SUBJECT_LENGTH = 100_000
_NUMERIC_PATTERN = re.compile(
    r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"
)


def _as_number(value: object) -> float | None:
    """Return a finite float for numbers and strict decimal strings."""

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        text = value.strip()
        if not text or _NUMERIC_PATTERN.fullmatch(text) is None:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _scalar_equal(left: object, right: object) -> bool:
    """Compare scalars using documented numeric/string coercion rules."""

    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    if isinstance(left, (int, float)) and isinstance(right, str):
        number = _as_number(right)
        return number is not None and float(left) == number
    if isinstance(left, str) and isinstance(right, (int, float)):
        number = _as_number(left)
        return number is not None and number == float(right)
    return left == right


def _ordered_pair(left: object, right: object) -> tuple[Any, Any] | None:
    """Return comparable operands, or ``None`` when ordering is invalid."""

    if isinstance(left, bool) or isinstance(right, bool) or left is None or right is None:
        return None
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        left_number, right_number = float(left), float(right)
        if math.isfinite(left_number) and math.isfinite(right_number):
            return left_number, right_number
        return None
    if isinstance(left, str) and isinstance(right, str):
        left_number, right_number = _as_number(left), _as_number(right)
        if left_number is not None and right_number is not None:
            return left_number, right_number
        return left, right
    if isinstance(left, (int, float)) and isinstance(right, str):
        right_number = _as_number(right)
        if right_number is not None and math.isfinite(float(left)):
            return float(left), right_number
        return None
    if isinstance(left, str) and isinstance(right, (int, float)):
        left_number = _as_number(left)
        if left_number is not None and math.isfinite(float(right)):
            return left_number, float(right)
        return None
    return None


def _resolve_path(attributes: Mapping[str, Any], path: str) -> object:
    """Resolve an exact key first, then nested mapping keys."""

    if path in attributes:
        return attributes[path]
    current: object = attributes
    for segment in path.split("."):
        if not isinstance(current, Mapping) or segment not in current:
            return _MISSING
        current = current[segment]
    return current


def resolve_attribute(context: EvaluationContext, path: str) -> object:
    """Resolve an attribute path, with ``user_id``/``tenant_id`` fallbacks."""

    normalized = path[len("attributes."):] if path.startswith("attributes.") else path
    resolved = _resolve_path(context.attributes, normalized)
    if resolved is not _MISSING:
        return resolved
    if normalized == "user_id" and context.user_id is not None:
        return context.user_id
    if normalized == "tenant_id" and context.tenant_id is not None:
        return context.tenant_id
    return _MISSING


def coerce_context(context: object | None) -> EvaluationContext:
    """Accept an EvaluationContext or a plain attribute mapping."""

    if context is None:
        return EvaluationContext()
    if isinstance(context, EvaluationContext):
        return context
    if isinstance(context, Mapping):
        return EvaluationContext(attributes=context)
    raise EvaluationError(
        "context must be an EvaluationContext or mapping",
        reason="invalid_context",
        details={"value_type": type(context).__name__},
    )


def _match_rule(rule: TargetingRule, context: EvaluationContext) -> bool:
    actual = resolve_attribute(context, rule.attribute)
    operator = rule.operator
    if operator is RuleOperator.EXISTS:
        expected = True if not rule.values else bool(rule.values[0])
        exists = actual is not _MISSING
        return exists is expected
    if actual is _MISSING:
        return False
    expected_value = rule.values[0]
    if operator is RuleOperator.EQ:
        return _scalar_equal(actual, expected_value)
    if operator is RuleOperator.NEQ:
        return not _scalar_equal(actual, expected_value)
    if operator is RuleOperator.IN:
        return any(_scalar_equal(actual, item) for item in rule.values)
    if operator is RuleOperator.NOT_IN:
        return not any(_scalar_equal(actual, item) for item in rule.values)
    if operator is RuleOperator.CONTAINS:
        if isinstance(actual, str):
            return isinstance(expected_value, str) and expected_value in actual
        if isinstance(actual, Mapping):
            return any(_scalar_equal(key, expected_value) for key in actual)
        if isinstance(actual, (tuple, list, frozenset, set)):
            return any(_scalar_equal(item, expected_value) for item in actual)
        return False
    if operator in (
        RuleOperator.GT,
        RuleOperator.GTE,
        RuleOperator.LT,
        RuleOperator.LTE,
    ):
        pair = _ordered_pair(actual, expected_value)
        if pair is None:
            return False
        left, right = pair
        try:
            if operator is RuleOperator.GT:
                return left > right
            if operator is RuleOperator.GTE:
                return left >= right
            if operator is RuleOperator.LT:
                return left < right
            return left <= right
        except TypeError:
            return False
    if operator is RuleOperator.REGEX:
        if not isinstance(actual, str):
            return False
        if len(actual) > _MAX_REGEX_SUBJECT_LENGTH:
            return False
        try:
            pattern = re.compile(expected_value)
        except re.error as exc:
            raise EvaluationError(
                "REGEX rule pattern failed to compile during evaluation",
                reason="invalid_regex",
                details={"pattern": expected_value},
            ) from exc
        try:
            return pattern.search(actual) is not None
        except re.error as exc:
            raise EvaluationError(
                "REGEX evaluation failed",
                reason="regex_evaluation_error",
                details={"pattern": expected_value},
            ) from exc
    if operator is RuleOperator.SEMVER_GTE:
        if not isinstance(actual, str) or not isinstance(expected_value, str):
            return False
        try:
            parse_semver(actual)
            return compare_semver(actual, expected_value) >= 0
        except InvalidRuleError:
            return False
    raise EvaluationError(
        f"Unsupported targeting operator {operator!r}",
        reason="unsupported_operator",
    )


def _serve_variant(flag: Flag, variant_name: str) -> Variant:
    try:
        return flag.variant(variant_name)
    except Exception as exc:
        raise EvaluationError(
            f"Flag {flag.key!r} references missing variant {variant_name!r}",
            flag_key=flag.key,
            reason="missing_variant",
        ) from exc


class FlagEvaluator:
    """Evaluate immutable flags with deterministic precedence and rollouts."""

    def evaluate(
        self,
        flag: Flag | None,
        context: EvaluationContext | Mapping[str, Any] | None = None,
        *,
        flag_key: str | None = None,
    ) -> EvaluationResult:
        """Evaluate one flag.

        Precedence is: missing flag, disabled flag, ordered targeting rules,
        percentage rollout, then the default variant.
        """

        if flag is None:
            key = flag_key if flag_key is not None else "unknown"
            try:
                return EvaluationResult.not_found(key)
            except FlagValidationError as exc:
                raise EvaluationError(
                    f"Missing flag key {key!r} is invalid",
                    flag_key=key,
                    reason="invalid_missing_flag_key",
                ) from exc
        if not isinstance(flag, Flag):
            raise EvaluationError(
                "evaluate expects a Flag or None",
                reason="invalid_flag",
                details={"value_type": type(flag).__name__},
            )
        normalized_context = coerce_context(context)
        if not flag.enabled:
            variant = _serve_variant(flag, flag.default_variant)
            return EvaluationResult(
                flag_key=flag.key,
                variant=variant.name,
                value=variant.value,
                reason=EvaluationReason.FLAG_DISABLED,
            )
        for index, rule in enumerate(flag.rules):
            try:
                matched = _match_rule(rule, normalized_context)
            except EvaluationError as exc:
                raise EvaluationError(
                    str(exc),
                    flag_key=flag.key,
                    reason=exc.reason,
                    details={**dict(exc.details), "rule_index": index},
                ) from exc
            if matched:
                variant = _serve_variant(flag, rule.variant)
                return EvaluationResult(
                    flag_key=flag.key,
                    variant=variant.name,
                    value=variant.value,
                    reason=EvaluationReason.RULE_MATCH,
                    rule_index=index,
                )
        if flag.rollout is not None:
            rollout = flag.rollout
            bucketing_value = resolve_attribute(normalized_context, rollout.attribute)
            bucket: int | None = None
            if bucketing_value is not _MISSING:
                salt = effective_salt(flag.salt, rollout.salt)
                bucket = bucket_for(flag.key, bucketing_value, salt=salt)
            if bucket is not None and in_rollout(
                rollout.percentage,
                flag_key=flag.key,
                value=bucketing_value,
                salt=effective_salt(flag.salt, rollout.salt),
            ):
                variant = _serve_variant(flag, rollout.variant)
                return EvaluationResult(
                    flag_key=flag.key,
                    variant=variant.name,
                    value=variant.value,
                    reason=EvaluationReason.ROLLOUT,
                    bucket=bucket,
                )
            variant = _serve_variant(flag, flag.default_variant)
            return EvaluationResult(
                flag_key=flag.key,
                variant=variant.name,
                value=variant.value,
                reason=EvaluationReason.DEFAULT,
                bucket=bucket,
            )
        variant = _serve_variant(flag, flag.default_variant)
        return EvaluationResult(
            flag_key=flag.key,
            variant=variant.name,
            value=variant.value,
            reason=EvaluationReason.DEFAULT,
        )

    def evaluate_all(
        self,
        flags: Iterable[Flag] | Mapping[str, Flag | None],
        context: EvaluationContext | Mapping[str, Any] | None = None,
    ) -> dict[str, EvaluationResult]:
        """Evaluate a collection of flags and return results keyed by flag key."""

        normalized_context = coerce_context(context)
        results: dict[str, EvaluationResult] = {}
        if isinstance(flags, Mapping):
            items = sorted(flags.items(), key=lambda item: str(item[0]))
            for key, flag in items:
                results[str(key)] = self.evaluate(
                    flag,
                    normalized_context,
                    flag_key=str(key),
                )
            return results
        try:
            iterator = iter(flags)
        except TypeError as exc:
            raise EvaluationError(
                "flags must be an iterable of Flag objects or a mapping",
                reason="invalid_flags",
            ) from exc
        for flag in iterator:
            if not isinstance(flag, Flag):
                raise EvaluationError(
                    "evaluate_all expects Flag objects",
                    reason="invalid_flag",
                    details={"value_type": type(flag).__name__},
                )
            results[flag.key] = self.evaluate(flag, normalized_context)
        return results


__all__ = [
    "FlagEvaluator",
    "coerce_context",
    "resolve_attribute",
]
