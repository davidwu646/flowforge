"""Sort specification parsing and stable in-memory record sorting."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from functools import cmp_to_key
from typing import Any

from .errors import SortSyntaxError, SortValidationError
from .filtering import FieldType, _coerce_record_value, normalize_schema

DEFAULT_MAX_SORT_FIELDS = 8

_FIELD_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_NATURAL_PATTERN = re.compile(r"([0-9]+)")


class SortDirection(StrEnum):
    """Sort direction for one field."""

    ASC = "asc"
    DESC = "desc"


@dataclass(frozen=True, slots=True)
class SortOptions:
    """Behavioral options applied while sorting and comparing records."""

    nulls: str = "last"
    case_insensitive: bool = False
    natural: bool = False
    max_fields: int = DEFAULT_MAX_SORT_FIELDS

    def __post_init__(self) -> None:
        if self.nulls not in ("first", "last"):
            raise SortValidationError(
                f"nulls must be 'first' or 'last', got {self.nulls!r}",
                details={"nulls": repr(self.nulls)},
            )
        for name in ("case_insensitive", "natural"):
            if not isinstance(getattr(self, name), bool):
                raise SortValidationError(
                    f"{name} must be a boolean",
                    details={"field": name},
                )
        if (
            isinstance(self.max_fields, bool)
            or not isinstance(self.max_fields, int)
            or self.max_fields <= 0
        ):
            raise SortValidationError(
                "max_fields must be a positive integer",
                details={"max_fields": repr(self.max_fields)},
            )


@dataclass(frozen=True, slots=True)
class SortField:
    """One allowlisted sort field and its direction."""

    field: str
    direction: SortDirection | str = SortDirection.ASC

    def __post_init__(self) -> None:
        if not isinstance(self.field, str) or not _FIELD_PATTERN.fullmatch(self.field):
            raise SortSyntaxError(
                f"Invalid sort field {self.field!r}",
                details={"field": repr(self.field)},
            )
        try:
            direction = SortDirection(self.direction)
        except (TypeError, ValueError) as exc:
            raise SortValidationError(
                f"Invalid sort direction {self.direction!r}",
                details={"field": self.field, "direction": repr(self.direction)},
            ) from exc
        object.__setattr__(self, "direction", direction)

    def to_string(self) -> str:
        """Render the field as a signed sort token."""

        prefix = "+" if self.direction is SortDirection.ASC else "-"
        return f"{prefix}{self.field}"


@dataclass(frozen=True, slots=True)
class SortSpec:
    """Validated multi-key sort specification."""

    fields: tuple[SortField, ...] = ()

    def __post_init__(self) -> None:
        fields = tuple(self.fields)
        seen: set[str] = set()
        for field in fields:
            if not isinstance(field, SortField):
                raise SortValidationError("sort fields must be SortField instances")
            if field.field in seen:
                raise SortValidationError(
                    f"Duplicate sort field {field.field!r}",
                    details={"field": field.field},
                )
            seen.add(field.field)
        object.__setattr__(self, "fields", fields)

    @property
    def is_empty(self) -> bool:
        """Return whether the specification has no fields."""

        return not self.fields

    def to_string(self) -> str:
        """Render the specification in canonical ``-field,+field`` form."""

        return ",".join(field.to_string() for field in self.fields)

    def __str__(self) -> str:
        return self.to_string()

    def fingerprint(self, options: SortOptions | None = None) -> str:
        """Return a stable SHA-256 fingerprint of fields, directions, and options."""

        active = options if options is not None else SortOptions()
        payload = {
            "fields": [[field.field, field.direction.value] for field in self.fields],
            "nulls": active.nulls,
            "case_insensitive": active.case_insensitive,
            "natural": active.natural,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def parse_sort(
    sort_str: str | None,
    schema: Mapping[str, Any],
    *,
    options: SortOptions | None = None,
) -> SortSpec:
    """Parse ``-created_at,+name`` against an allowlisted field schema."""

    active_options = options if options is not None else SortOptions()
    if not isinstance(active_options, SortOptions):
        raise SortValidationError("options must be a SortOptions instance")
    fields = normalize_schema(schema)
    if sort_str is None:
        return SortSpec(())
    if not isinstance(sort_str, str):
        raise SortSyntaxError("sort must be a string")
    if "\x00" in sort_str:
        raise SortSyntaxError("sort must not contain NUL characters")
    raw = sort_str.strip()
    if not raw:
        return SortSpec(())
    tokens = [token.strip() for token in raw.split(",")]
    if any(not token for token in tokens):
        raise SortSyntaxError("sort contains an empty field")
    if len(tokens) > active_options.max_fields:
        raise SortValidationError(
            f"sort accepts at most {active_options.max_fields} fields",
            details={"count": len(tokens), "max_fields": active_options.max_fields},
        )
    parsed: list[SortField] = []
    seen: set[str] = set()
    for token in tokens:
        direction = SortDirection.ASC
        field_name = token
        if token[0] in "+-":
            direction = SortDirection.ASC if token[0] == "+" else SortDirection.DESC
            field_name = token[1:]
        if not field_name or not _FIELD_PATTERN.fullmatch(field_name):
            raise SortSyntaxError(
                f"Invalid sort token {token!r}",
                details={"token": token},
            )
        if field_name not in fields:
            raise SortValidationError(
                f"Unknown sort field {field_name!r}",
                details={"field": field_name},
            )
        if field_name in seen:
            raise SortValidationError(
                f"Duplicate sort field {field_name!r}",
                details={"field": field_name},
            )
        seen.add(field_name)
        parsed.append(SortField(field_name, direction))
    return SortSpec(tuple(parsed))


def natural_sort_key(
    value: str,
    *,
    case_insensitive: bool = False,
) -> tuple[tuple[int, Any], ...]:
    """Return a bounded natural-sort key for strings containing digits."""

    if not isinstance(value, str):
        raise SortValidationError("natural_sort_key expects a string")
    text = value.casefold() if case_insensitive else value
    parts: list[tuple[int, Any]] = []
    for part in _NATURAL_PATTERN.split(text):
        if not part:
            continue
        if part.isdigit():
            stripped = part.lstrip("0") or "0"
            prefix = int(stripped[:100])
            parts.append((0, len(stripped), prefix))
        else:
            parts.append((1, part))
    return tuple(parts)


def _normalized_value(
    value: Any,
    options: SortOptions,
    field_type: FieldType | None = None,
) -> tuple[str, Any] | None:
    if value is None:
        return None
    if field_type in (FieldType.DATE, FieldType.DATETIME) and isinstance(value, str):
        coerced = _coerce_record_value(
            type("_CursorField", (), {"field_type": field_type, "name": "cursor"})(),
            value,
        )
        if coerced is not None and str(coerced) != "invalid":
            value = coerced
    if isinstance(value, str):
        text = value.casefold() if options.case_insensitive else value
        if options.natural:
            return ("s", natural_sort_key(text, case_insensitive=False))
        return ("s", text)
    if isinstance(value, bool):
        return ("b", value)
    if isinstance(value, (int, float)):
        return ("n", value)
    if isinstance(value, (date, datetime)):
        return ("d", value.isoformat())
    return ("o", str(value))


def _lookup_path(record: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    current: Any = record
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _compare_non_null(left: Any, right: Any) -> int:
    if left == right:
        return 0
    try:
        return -1 if left < right else 1
    except TypeError:
        left_fallback = (type(left).__name__, repr(left))
        right_fallback = (type(right).__name__, repr(right))
        return -1 if left_fallback < right_fallback else 1


def build_comparator(
    spec: SortSpec,
    *,
    options: SortOptions | None = None,
    schema: Mapping[str, Any] | None = None,
) -> Callable[[Mapping[str, Any], Mapping[str, Any]], int]:
    """Build a comparator for *spec*, including an ascending id tie-breaker."""

    if not isinstance(spec, SortSpec):
        raise SortValidationError("spec must be a SortSpec instance")
    active = options if options is not None else SortOptions()
    normalized_schema = normalize_schema(schema) if schema is not None else {}

    def normalized_for(field_name: str, record: Mapping[str, Any]) -> tuple[str, Any] | None:
        exists, raw_value = _lookup_path(record, field_name)
        if not exists:
            return None
        definition = normalized_schema.get(field_name)
        field_type = definition.field_type if definition is not None else None
        return _normalized_value(raw_value, active, field_type)

    def compare(left: Mapping[str, Any], right: Mapping[str, Any]) -> int:
        for sort_field in spec.fields:
            left_value = normalized_for(sort_field.field, left)
            right_value = normalized_for(sort_field.field, right)
            if left_value is None and right_value is None:
                continue
            if left_value is None:
                return -1 if active.nulls == "first" else 1
            if right_value is None:
                return 1 if active.nulls == "first" else -1
            result = _compare_non_null(left_value, right_value)
            if result:
                if sort_field.direction is SortDirection.DESC:
                    return -result
                return result
        left_id = left.get("id")
        right_id = right.get("id")
        if left_id == right_id:
            return 0
        if left_id is None:
            return 1
        if right_id is None:
            return -1
        return _compare_non_null(left_id, right_id)

    return compare


def sort_records(
    records: Sequence[Mapping[str, Any]],
    sort_spec: SortSpec | str | None,
    schema: Mapping[str, Any],
    *,
    options: SortOptions | None = None,
) -> list[Mapping[str, Any]]:
    """Return a stably sorted copy of *records* without mutating the input."""

    active = options if options is not None else SortOptions()
    if isinstance(sort_spec, str) or sort_spec is None:
        spec = parse_sort(sort_spec, schema, options=active)
    elif isinstance(sort_spec, SortSpec):
        fields = normalize_schema(schema)
        for field in sort_spec.fields:
            if field.field not in fields:
                raise SortValidationError(
                    f"Unknown sort field {field.field!r}",
                    details={"field": field.field},
                )
        spec = sort_spec
    else:
        raise SortValidationError("sort_spec must be a string, SortSpec, or None")
    if spec.is_empty:
        return list(records)
    compare = build_comparator(spec, options=active, schema=schema)
    return sorted(records, key=cmp_to_key(compare))


__all__ = [
    "DEFAULT_MAX_SORT_FIELDS",
    "SortDirection",
    "SortField",
    "SortOptions",
    "SortSpec",
    "build_comparator",
    "natural_sort_key",
    "parse_sort",
    "sort_records",
]
