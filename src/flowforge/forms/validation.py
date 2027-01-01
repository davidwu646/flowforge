"""Submission coercion and validation for human-task forms."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlparse

from .errors import ComputedFieldError, FieldError, SubmissionValidationError
from .schema import (
    MAX_RATING,
    MIN_RATING,
    FieldType,
    FormField,
    FormSchema,
    UnknownFieldPolicy,
    _coerce_unknown_policy,
    expression_names,
    _compile_expression,
    _evaluate_expression,
)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_INTEGER_RE = re.compile(r"^[+-]?\d+$")
_TRUE_STRINGS = frozenset({"true", "1", "yes", "y", "on"})
_FALSE_STRINGS = frozenset({"false", "0", "no", "n", "off"})
_FILE_REF_KEYS = frozenset({"id", "name", "url", "size", "content_type", "checksum"})


class _FieldCoercionError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _is_empty(value: object) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def _parse_date(value: object) -> date:
    if isinstance(value, datetime):
        raise _FieldCoercionError("invalid_type", "date value must not include a time")
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise _FieldCoercionError("invalid_type", "date must be an ISO date string")
    text = value.strip()
    if len(text) != 10:
        raise _FieldCoercionError("invalid_date", "date must use YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise _FieldCoercionError("invalid_date", "date must use YYYY-MM-DD") from exc


def _parse_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise _FieldCoercionError("invalid_datetime", "datetime must be ISO 8601") from exc
    else:
        raise _FieldCoercionError("invalid_type", "datetime must be an ISO datetime string")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coerce_file_ref(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise _FieldCoercionError("invalid_file_ref", "file_ref must be an object")
    unknown = sorted(str(key) for key in value if key not in _FILE_REF_KEYS)
    if unknown:
        raise _FieldCoercionError("invalid_file_ref", f"file_ref contains unknown key {unknown[0]!r}")
    file_id = value.get("id")
    if not isinstance(file_id, str) or not file_id.strip():
        raise _FieldCoercionError("invalid_file_ref", "file_ref.id must be a non-empty string")
    result: dict[str, Any] = {"id": file_id.strip()}
    for key in ("name", "url", "content_type", "checksum"):
        if key in value and value[key] is not None:
            if not isinstance(value[key], str):
                raise _FieldCoercionError("invalid_file_ref", f"file_ref.{key} must be a string")
            result[key] = value[key]
    if "size" in value and value["size"] is not None:
        size = value["size"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise _FieldCoercionError("invalid_file_ref", "file_ref.size must be a non-negative integer")
        result["size"] = size
    return result


def _coerce_rating(value: object, field: FormField) -> int:
    if isinstance(value, bool):
        raise _FieldCoercionError("invalid_type", "rating must be an integer")
    if isinstance(value, int):
        rating = value
    elif isinstance(value, str) and _INTEGER_RE.fullmatch(value.strip()):
        rating = int(value.strip())
    else:
        raise _FieldCoercionError("invalid_type", "rating must be an integer")
    low = field.validators.get("min_value", MIN_RATING)
    high = field.validators.get("max_value", MAX_RATING)
    if rating < low or rating > high:
        raise _FieldCoercionError(
            "out_of_range", f"rating must be between {low} and {high}"
        )
    return rating


def _coerce_value(field: FormField, value: object) -> Any:
    kind = field.type
    if kind in {FieldType.TEXT, FieldType.TEXTAREA, FieldType.HIDDEN}:
        if not isinstance(value, str):
            raise _FieldCoercionError("invalid_type", f"{kind.value} must be a string")
        return value
    if kind is FieldType.NUMBER:
        if isinstance(value, bool):
            raise _FieldCoercionError("invalid_type", "number must be numeric")
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str):
            try:
                number = float(value.strip())
            except ValueError as exc:
                raise _FieldCoercionError("invalid_number", "number must be numeric") from exc
        else:
            raise _FieldCoercionError("invalid_type", "number must be numeric")
        if not math.isfinite(number):
            raise _FieldCoercionError("invalid_number", "number must be finite")
        return number
    if kind is FieldType.INTEGER:
        if isinstance(value, bool):
            raise _FieldCoercionError("invalid_type", "integer must be a whole number")
        if isinstance(value, int):
            return value
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            return int(value)
        if isinstance(value, str) and _INTEGER_RE.fullmatch(value.strip()):
            return int(value.strip())
        raise _FieldCoercionError("invalid_integer", "integer must be a whole number")
    if kind is FieldType.BOOLEAN:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in _TRUE_STRINGS:
                return True
            if lowered in _FALSE_STRINGS:
                return False
        raise _FieldCoercionError("invalid_boolean", "boolean must be true or false")
    if kind is FieldType.SELECT:
        if not isinstance(value, str):
            raise _FieldCoercionError("invalid_type", "select value must be a string")
        if value not in field.options:
            raise _FieldCoercionError("invalid_option", "value is not one of the available options")
        return value
    if kind is FieldType.MULTISELECT:
        if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, (list, tuple, set, frozenset)):
            raise _FieldCoercionError("invalid_type", "multiselect value must be a list")
        result: list[str] = []
        for item in value:
            if not isinstance(item, str) or item not in field.options:
                raise _FieldCoercionError("invalid_option", "value contains an unavailable option")
            if item in result:
                raise _FieldCoercionError("duplicate_option", "multiselect options must be unique")
            result.append(item)
        return result
    if kind is FieldType.DATE:
        return _parse_date(value)
    if kind is FieldType.DATETIME:
        return _parse_datetime(value)
    if kind is FieldType.EMAIL:
        if not isinstance(value, str):
            raise _FieldCoercionError("invalid_type", "email must be a string")
        email = value.strip()
        if not _EMAIL_RE.fullmatch(email):
            raise _FieldCoercionError("invalid_email", "email address is invalid")
        return email
    if kind is FieldType.URL:
        if not isinstance(value, str):
            raise _FieldCoercionError("invalid_type", "url must be a string")
        url = value.strip()
        if any(character.isspace() for character in url):
            raise _FieldCoercionError("invalid_url", "url is invalid")
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise _FieldCoercionError("invalid_url", "url must be an absolute http or https URL")
        return url
    if kind is FieldType.FILE_REF:
        return _coerce_file_ref(value)
    if kind is FieldType.RATING:
        return _coerce_rating(value, field)
    raise _FieldCoercionError("invalid_type", f"unsupported field type {kind.value!r}")


def _validate_field_rules(field: FormField, value: Any) -> list[FieldError]:
    errors: list[FieldError] = []
    validators = field.validators
    if isinstance(value, str):
        length = len(value)
        if "min_length" in validators and length < validators["min_length"]:
            errors.append(
                FieldError(field.name, "too_short", f"must be at least {validators['min_length']} characters")
            )
        if "max_length" in validators and length > validators["max_length"]:
            errors.append(
                FieldError(field.name, "too_long", f"must be at most {validators['max_length']} characters")
            )
        if "pattern" in validators and re.search(validators["pattern"], value) is None:
            errors.append(FieldError(field.name, "pattern_mismatch", "value does not match the required pattern"))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "min_value" in validators and value < validators["min_value"]:
            errors.append(
                FieldError(field.name, "too_small", f"must be at least {validators['min_value']}")
            )
        if "max_value" in validators and value > validators["max_value"]:
            errors.append(
                FieldError(field.name, "too_large", f"must be at most {validators['max_value']}")
            )
    if isinstance(value, list):
        if "min_items" in validators and len(value) < validators["min_items"]:
            errors.append(
                FieldError(field.name, "too_few", f"select at least {validators['min_items']} options")
            )
        if "max_items" in validators and len(value) > validators["max_items"]:
            errors.append(
                FieldError(field.name, "too_many", f"select at most {validators['max_items']} options")
            )
    return errors


def _coerce_unknown_policy_override(
    policy: UnknownFieldPolicy | str | None,
) -> UnknownFieldPolicy | None:
    return None if policy is None else _coerce_unknown_policy(policy)


def _computed_fields_in_order(schema: FormSchema) -> tuple[FormField, ...]:
    remaining = {field.name: field for field in schema.fields if field.computed is not None}
    ordered: list[FormField] = []
    while remaining:
        progressed = False
        for name, field in tuple(remaining.items()):
            tree = _compile_expression(field.computed or "", field_name=name)
            if expression_names(tree) & remaining.keys():
                continue
            ordered.append(field)
            del remaining[name]
            progressed = True
        if not progressed:
            break
    return tuple(ordered)


def _evaluate_computed(
    context: dict[str, Any],
    ordered: tuple[FormField, ...],
    *,
    visible: Mapping[str, bool] | None = None,
) -> dict[str, FieldError]:
    errors: dict[str, FieldError] = {}
    for field in ordered:
        if visible is not None and not visible.get(field.name, True):
            continue
        tree = _compile_expression(field.computed or "", field_name=field.name)
        refs = expression_names(tree)
        if any(ref not in context or context[ref] is None for ref in refs):
            continue
        try:
            context[field.name] = _evaluate_expression(tree, context, field_name=field.name)
        except ComputedFieldError as exc:
            errors[field.name] = FieldError(field.name, "computed_error", str(exc))
    return errors


def collect_field_errors(
    schema: FormSchema,
    values: Mapping[str, Any],
    *,
    partial: bool = False,
    unknown_field_policy: UnknownFieldPolicy | str | None = None,
) -> tuple[FieldError, ...]:
    """Return all field errors for a submission without mutating the input."""

    if not isinstance(schema, FormSchema):
        raise TypeError("schema must be a FormSchema")
    if not isinstance(partial, bool):
        raise TypeError("partial must be a boolean")
    if not isinstance(values, Mapping):
        return (FieldError("", "invalid_payload", "submission values must be a mapping"),)
    policy = _coerce_unknown_policy_override(unknown_field_policy) or schema.unknown_field_policy
    errors: list[FieldError] = []
    known = set(schema.field_names)
    unknown = [key for key in values if not isinstance(key, str) or key not in known]
    if policy is UnknownFieldPolicy.REJECT:
        for key in unknown:
            errors.append(FieldError(str(key), "unknown_field", "field is not defined by this form"))

    coerced: dict[str, Any] = {}
    coercion_errors: dict[str, FieldError] = {}
    for field in schema.fields:
        if field.computed is not None or field.name not in values:
            continue
        raw = values[field.name]
        if _is_empty(raw):
            continue
        try:
            coerced[field.name] = _coerce_value(field, raw)
        except _FieldCoercionError as exc:
            coercion_errors[field.name] = FieldError(field.name, exc.code, exc.message)

    base_context: dict[str, Any] = {}
    for field in schema.fields:
        if field.computed is not None:
            continue
        if field.default is not None:
            base_context[field.name] = field.default
        if field.name in coerced:
            base_context[field.name] = coerced[field.name]

    ordered = _computed_fields_in_order(schema)
    tentative = dict(base_context)
    _evaluate_computed(tentative, ordered)
    visible = {field.name: field.is_visible(tentative) for field in schema.fields}
    context: dict[str, Any] = {}
    for field in schema.fields:
        if field.computed is not None or not visible[field.name]:
            continue
        if field.default is not None:
            context[field.name] = field.default
        if field.name in coerced:
            context[field.name] = coerced[field.name]
    for field in schema.fields:
        if field.computed is not None or not visible[field.name]:
            continue
        has_value = field.name in coerced
        if not has_value:
            raw_present = field.name in values and not _is_empty(values.get(field.name))
            if raw_present and field.name in coercion_errors:
                errors.append(coercion_errors[field.name])
                continue
            if field.default is not None:
                continue
            if field.required and not partial:
                errors.append(FieldError(field.name, "required", "this field is required"))
            continue
        errors.extend(_validate_field_rules(field, coerced[field.name]))
        if field.type is FieldType.RATING:
            value = coerced[field.name]
            low = field.validators.get("min_value", MIN_RATING)
            high = field.validators.get("max_value", MAX_RATING)
            if value < low or value > high:
                errors.append(
                    FieldError(field.name, "too_small" if value < low else "too_large", "rating is out of bounds")
                )

    computed_errors = _evaluate_computed(context, ordered, visible=visible)
    for field in schema.fields:
        if field.computed is not None and visible[field.name] and field.name in computed_errors:
            errors.append(computed_errors[field.name])
    return tuple(errors)


def validate_submission(
    schema: FormSchema,
    values: Mapping[str, Any],
    *,
    partial: bool = False,
    unknown_field_policy: UnknownFieldPolicy | str | None = None,
) -> dict[str, Any]:
    """Validate and return cleaned values, raising all field errors together."""

    if not isinstance(schema, FormSchema):
        raise TypeError("schema must be a FormSchema")
    if not isinstance(partial, bool):
        raise TypeError("partial must be a boolean")
    if not isinstance(values, Mapping):
        raise SubmissionValidationError(
            "Form submission must be a mapping",
            (FieldError("", "invalid_payload", "submission values must be a mapping"),),
        )
    errors = collect_field_errors(
        schema,
        values,
        partial=partial,
        unknown_field_policy=unknown_field_policy,
    )
    if errors:
        raise SubmissionValidationError(
            f"Form submission has {len(errors)} validation error(s)",
            errors,
        )
    ordered = _computed_fields_in_order(schema)
    coerced_all: dict[str, Any] = {}
    for field in schema.fields:
        if field.computed is not None:
            continue
        if field.name in values and not _is_empty(values[field.name]):
            try:
                coerced_all[field.name] = _coerce_value(field, values[field.name])
            except _FieldCoercionError:
                pass

    tentative: dict[str, Any] = {}
    for field in schema.fields:
        if field.computed is not None:
            continue
        if field.default is not None:
            tentative[field.name] = field.default
        if field.name in coerced_all:
            tentative[field.name] = coerced_all[field.name]
    _evaluate_computed(tentative, ordered)
    visible = {field.name: field.is_visible(tentative) for field in schema.fields}

    cleaned: dict[str, Any] = {}
    for field in schema.fields:
        if field.computed is not None or not visible[field.name]:
            continue
        if field.name not in values:
            if field.default is not None:
                cleaned[field.name] = field.default
            continue
        if _is_empty(values[field.name]):
            continue
        cleaned[field.name] = coerced_all.get(field.name)
        if field.name not in coerced_all:
            cleaned[field.name] = _coerce_value(field, values[field.name])

    context = dict(cleaned)
    _evaluate_computed(context, ordered, visible=visible)
    return context


__all__ = [
    "collect_field_errors",
    "validate_submission",
]
