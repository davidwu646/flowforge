"""Immutable workflow template models, placeholder checks, and version ordering."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Final

from ._core import (
    MAX_DEFINITION_DEPTH,
    MAX_DEFINITION_NODES,
    MAX_DEFINITION_STRING_LENGTH,
    MAX_PATTERN_LENGTH,
    ParameterType,
    ParameterValidation,
    TemplateParameterValidation,
    canonical_json,
    clone_json_value,
    coerce_parameter_type,
    coerce_value,
    definition_checksum,
    freeze_value,
    matches_type,
    thaw_value,
)
from .errors import ParameterValidationError, TemplatePlaceholderError, TemplateValidationError

MAX_TEMPLATE_ID_LENGTH: Final = 128
MAX_NAME_LENGTH: Final = 200
MAX_VERSION_LENGTH: Final = 64
MAX_DESCRIPTION_LENGTH: Final = 2_000
MAX_TAGS: Final = 50
MAX_TAG_LENGTH: Final = 64
TEMPLATE_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
PARAMETER_NAME_PATTERN: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
SEMVER_ISH_PATTERN: Final = re.compile(
    r"^(0|[1-9]\d*)(?:\.(0|[1-9]\d*))?(?:\.(0|[1-9]\d*))?"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
SHA256_PATTERN: Final = re.compile(r"^[0-9a-fA-F]{64}$")
_ANY_TOKEN_PATTERN: Final = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)
_TEMPLATE_NAME_VARIABLES: Final = frozenset({"id", "name", "version"})


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class TemplateParameter:
    """Definition and validation rules for one workflow template parameter."""

    name: str
    type: ParameterType | str = ParameterType.STRING
    required: bool = True
    default: Any = None
    description: str = ""
    validation: ParameterValidation | Mapping[str, Any] | None = None
    secret: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or PARAMETER_NAME_PATTERN.fullmatch(self.name) is None:
            raise TemplateValidationError("parameter name must be a valid identifier", field="name")
        normalized_type = coerce_parameter_type(self.type)
        if not isinstance(self.required, bool):
            raise TemplateValidationError("parameter required flag must be a boolean", field="required")
        if not isinstance(self.secret, bool):
            raise TemplateValidationError("parameter secret flag must be a boolean", field="secret")
        if not isinstance(self.description, str):
            raise TemplateValidationError("parameter description must be a string", field="description")
        if len(self.description) > MAX_DESCRIPTION_LENGTH or "\x00" in self.description:
            raise TemplateValidationError("parameter description is invalid or too long", field="description")
        raw_validation = self.validation
        if raw_validation is None:
            normalized_validation = ParameterValidation()
        elif isinstance(raw_validation, ParameterValidation):
            normalized_validation = raw_validation
        elif isinstance(raw_validation, Mapping):
            normalized_validation = ParameterValidation.from_dict(raw_validation)
        else:
            raise TemplateValidationError(
                "parameter validation must be ParameterValidation or a mapping", field="validation"
            )
        object.__setattr__(self, "type", normalized_type)
        object.__setattr__(self, "validation", normalized_validation)
        _validate_parameter_schema(self)
        if self.default is not None:
            if self.secret:
                raise TemplateValidationError(
                    "secret parameters must not declare an inline default",
                    field="default",
                    reason="secret_default_forbidden",
                )
            try:
                cloned = clone_json_value(self.default, field_name="default")
                validated = coerce_parameter_value(self, cloned, coerce=False)
            except ParameterValidationError as exc:
                raise TemplateValidationError(
                    f"Invalid default for parameter {self.name!r}",
                    field="default",
                    reason=exc.reason or "invalid_default",
                    details={"parameter": self.name},
                ) from exc
            object.__setattr__(self, "default", freeze_value(validated))

    @property
    def has_default(self) -> bool:
        """Return whether the parameter declares an explicit default value."""

        return self.default is not None

    def coerce_and_validate(self, value: Any, *, coerce: bool = True) -> Any:
        """Coerce and validate one supplied parameter value."""

        return coerce_parameter_value(self, value, coerce=coerce)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TemplateParameter:
        """Build a parameter from a JSON-compatible mapping."""

        if not isinstance(data, Mapping):
            raise TemplateValidationError("parameter definition must be a mapping", field="parameters")
        payload = dict(data)
        allowed = {"name", "type", "required", "default", "description", "validation", "secret"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise TemplateValidationError(
                f"Unknown parameter field: {unknown[0]}", field="parameters", reason="unknown_field"
            )
        if "name" not in payload:
            raise TemplateValidationError("parameter name is required", field="parameters")
        return cls(**payload)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible parameter definition."""

        return {
            "name": self.name,
            "type": self.type.value,
            "required": self.required,
            "default": thaw_value(self.default),
            "description": self.description,
            "validation": self.validation.to_dict(),
            "secret": self.secret,
        }


def _validate_parameter_schema(parameter: TemplateParameter) -> None:
    validation = parameter.validation
    parameter_type = parameter.type
    if parameter_type is ParameterType.ENUM and len(
        {_choice_kind(choice) for choice in validation.choices}
    ) > 1:
        raise TemplateValidationError(
            "enum choices must use one consistent value type", field="validation.choices"
        )
    if validation.pattern is not None:
        if parameter_type not in (ParameterType.STRING, ParameterType.ENUM):
            raise TemplateValidationError(
                "validation.pattern is only supported for string and enum parameters",
                field="validation.pattern",
            )
        if parameter_type is ParameterType.ENUM and any(
            not isinstance(choice, str) for choice in validation.choices
        ):
            raise TemplateValidationError(
                "enum parameters with a pattern require string choices", field="validation.choices"
            )
        if parameter_type is ParameterType.ENUM and any(
            re.search(validation.pattern, choice) is None for choice in validation.choices
        ):
            raise TemplateValidationError(
                "enum choices must satisfy validation.pattern", field="validation.choices"
            )
    if parameter_type is ParameterType.ENUM and not validation.choices:
        raise TemplateValidationError(
            "enum parameters require non-empty validation.choices", field="validation.choices"
        )
    if validation.choices and parameter_type is not ParameterType.ENUM:
        if any(not matches_type(parameter_type, choice) for choice in validation.choices):
            raise TemplateValidationError(
                "validation.choices must match the parameter type", field="validation.choices"
            )
    if validation.item_type is not None and parameter_type is not ParameterType.LIST:
        raise TemplateValidationError(
            "validation.item_type is only supported for list parameters",
            field="validation.item_type",
        )
    if validation.min is not None or validation.max is not None:
        if parameter_type in (ParameterType.BOOL, ParameterType.ENUM):
            raise TemplateValidationError(
                "validation.min/max are not supported for this parameter type", field="validation"
            )
        for name in ("min", "max"):
            bound = getattr(validation, name)
            if bound is None:
                continue
            if parameter_type is ParameterType.INT and not isinstance(bound, int):
                raise TemplateValidationError(
                    "integer parameter min/max bounds must be integers", field=f"validation.{name}"
                )
            if parameter_type in (ParameterType.STRING, ParameterType.LIST, ParameterType.OBJECT):
                if not isinstance(bound, int) or bound < 0:
                    raise TemplateValidationError(
                        "length/count min/max bounds must be non-negative integers",
                        field=f"validation.{name}",
                    )


def _choice_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "list"
    if isinstance(value, Mapping):
        return "object"
    return type(value).__name__


def coerce_parameter_value(
    parameter: TemplateParameter,
    value: Any,
    *,
    coerce: bool = True,
) -> Any:
    """Coerce a supplied value and enforce all parameter validation constraints."""

    if not isinstance(parameter, TemplateParameter):
        raise TemplateValidationError("parameter must be a TemplateParameter", field="parameter")
    return coerce_value(parameter.type, parameter.validation, parameter.name, value, coerce=coerce)


@dataclass(frozen=True, slots=True)
class _ParsedVersion:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] | None


def _parse_version(version: object) -> _ParsedVersion:
    if not isinstance(version, str) or len(version) > MAX_VERSION_LENGTH:
        raise TemplateValidationError("template version must be a semver-ish string", field="version")
    match = SEMVER_ISH_PATTERN.fullmatch(version)
    if match is None:
        raise TemplateValidationError("template version must be a semver-ish string", field="version")
    prerelease = match.group(4)
    return _ParsedVersion(
        major=int(match.group(1)),
        minor=int(match.group(2) or 0),
        patch=int(match.group(3) or 0),
        prerelease=tuple(prerelease.split(".")) if prerelease is not None else None,
    )


def is_prerelease(version: str) -> bool:
    """Return whether a semver-ish version carries a prerelease suffix."""

    return _parse_version(version).prerelease is not None


def version_sort_key(version: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    """Return a semantic-version ordering key; build metadata is ignored."""

    parsed = _parse_version(version)
    if parsed.prerelease is None:
        stable = 1
        prerelease_key: tuple[tuple[int, int | str], ...] = ()
    else:
        stable = 0
        prerelease_key = tuple(
            (0, int(identifier)) if identifier.isdigit() else (1, identifier)
            for identifier in parsed.prerelease
        )
    return (parsed.major, parsed.minor, parsed.patch, stable, prerelease_key)


def _scan_string_placeholders(
    text: str,
    parameter_names: frozenset[str],
    *,
    path: str,
    allow_template_variables: bool = False,
) -> list[str]:
    used: list[str] = []
    residual = text
    for match in _ANY_TOKEN_PATTERN.finditer(text):
        inner = match.group(1).strip()
        if inner.startswith("param."):
            name = inner[6:].strip()
            if PARAMETER_NAME_PATTERN.fullmatch(name) is None:
                raise TemplatePlaceholderError(match.group(0), path=path, reason="malformed_placeholder")
            if name not in parameter_names:
                raise TemplatePlaceholderError(match.group(0), path=path)
            if name not in used:
                used.append(name)
        elif allow_template_variables and inner.startswith("template."):
            if inner[9:].strip() not in _TEMPLATE_NAME_VARIABLES:
                raise TemplatePlaceholderError(
                    match.group(0), path=path, reason="unknown_template_variable"
                )
        residual = residual.replace(match.group(0), "", 1)
    if "{{param." in residual:
        offset = residual.index("{{param.")
        raise TemplatePlaceholderError(
            residual[offset : offset + 24], path=path, reason="malformed_placeholder"
        )
    return used


def _iter_strings(value: Any, path: str) -> Iterable[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _iter_strings(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _iter_strings(item, f"{path}[{index}]")


def validate_placeholder_references(
    definition: Mapping[str, Any],
    parameter_names: Iterable[str],
    *,
    name_pattern: str | None = None,
) -> tuple[str, ...]:
    """Validate placeholder references and return referenced parameter names in order."""

    names = frozenset(parameter_names)
    if not isinstance(definition, Mapping):
        raise TemplateValidationError("definition must be a mapping", field="definition")
    used: list[str] = []
    for path, text in _iter_strings(definition, "definition"):
        for name in _scan_string_placeholders(text, names, path=path):
            if name not in used:
                used.append(name)
    if name_pattern is not None:
        pattern = _normalize_name_pattern(name_pattern)
        for name in _scan_string_placeholders(
            pattern, names, path="name_pattern", allow_template_variables=True
        ):
            if name not in used:
                used.append(name)
    return tuple(used)


def _normalize_name_pattern(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 500 or "\x00" in value:
        raise TemplateValidationError(
            "name_pattern must be a non-empty string of at most 500 characters", field="name_pattern"
        )
    return value


def _normalize_parameters(value: object) -> tuple[TemplateParameter, ...]:
    if value is None:
        return ()
    if isinstance(value, Mapping):
        entries: list[tuple[str | None, object]] = list(value.items())
    elif isinstance(value, (str, bytes, bytearray)):
        raise TemplateValidationError("parameters must be a collection", field="parameters")
    else:
        try:
            entries = [(None, item) for item in value]  # type: ignore[union-attr]
        except TypeError as exc:
            raise TemplateValidationError("parameters must be a collection", field="parameters") from exc
    normalized: list[TemplateParameter] = []
    seen: set[str] = set()
    for mapping_name, item in entries:
        if isinstance(item, TemplateParameter):
            parameter = item
            if mapping_name is not None and mapping_name != parameter.name:
                raise TemplateValidationError(
                    "parameter mapping keys must match parameter names", field="parameters"
                )
        elif isinstance(item, Mapping):
            payload = dict(item)
            if mapping_name is not None:
                payload.setdefault("name", mapping_name)
            parameter = TemplateParameter.from_dict(payload)
        else:
            raise TemplateValidationError(
                "parameters must contain TemplateParameter definitions", field="parameters"
            )
        if parameter.name in seen:
            raise TemplateValidationError(
                f"Duplicate template parameter {parameter.name!r}", field="parameters"
            )
        seen.add(parameter.name)
        normalized.append(parameter)
    return tuple(normalized)


def _normalize_tags(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, bytearray, Mapping)):
        raise TemplateValidationError("tags must be a collection of strings", field="tags")
    try:
        items = list(value)  # type: ignore[arg-type]
    except TypeError as exc:
        raise TemplateValidationError("tags must be a collection of strings", field="tags") from exc
    if len(items) > MAX_TAGS:
        raise TemplateValidationError(f"tags may contain at most {MAX_TAGS} entries", field="tags")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise TemplateValidationError("tags must contain strings only", field="tags")
        tag = item.strip().casefold()
        if not tag:
            continue
        if len(tag) > MAX_TAG_LENGTH:
            raise TemplateValidationError("tag is too long", field="tags")
        if tag not in seen:
            seen.add(tag)
            normalized.append(tag)
    return tuple(normalized)


def _normalize_text(value: object, *, field_name: str, max_length: int, allow_empty: bool) -> str:
    if not isinstance(value, str):
        raise TemplateValidationError(f"{field_name} must be a string", field=field_name)
    normalized = value.strip()
    if not normalized and not allow_empty:
        raise TemplateValidationError(f"{field_name} must not be empty", field=field_name)
    if len(normalized) > max_length or "\x00" in normalized:
        raise TemplateValidationError(
            f"{field_name} must not exceed {max_length} characters or contain NUL", field=field_name
        )
    return normalized


def _coerce_timestamp(value: object, *, field_name: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise TemplateValidationError(f"{field_name} must be a valid timestamp", field=field_name) from exc
    if not isinstance(value, datetime):
        raise TemplateValidationError(
            f"{field_name} must be a datetime or ISO-8601 string", field=field_name
        )
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class WorkflowTemplate:
    """Immutable, validated workflow template with a canonical definition checksum."""

    template_id: str
    name: str
    version: str
    definition: Mapping[str, Any]
    description: str = ""
    tags: tuple[str, ...] = ()
    category: str = "general"
    author: str = ""
    parameters: tuple[TemplateParameter, ...] = ()
    created: datetime | str | None = None
    updated: datetime | str | None = None
    deprecated: bool = False
    draft: bool = False
    checksum: str | None = None
    name_pattern: str | None = None
    _warnings: tuple[str, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.template_id, str) or TEMPLATE_ID_PATTERN.fullmatch(self.template_id) is None:
            raise TemplateValidationError(
                "template_id must use letters, numbers, dot, dash, or underscore", field="template_id"
            )
        name = _normalize_text(self.name, field_name="name", max_length=MAX_NAME_LENGTH, allow_empty=False)
        description = _normalize_text(
            self.description, field_name="description", max_length=MAX_DESCRIPTION_LENGTH, allow_empty=True
        )
        author = _normalize_text(self.author, field_name="author", max_length=200, allow_empty=True)
        category = _normalize_text(
            self.category, field_name="category", max_length=64, allow_empty=False
        ).casefold()
        tags = _normalize_tags(self.tags)
        _parse_version(self.version)
        if not isinstance(self.deprecated, bool):
            raise TemplateValidationError("deprecated must be a boolean", field="deprecated")
        if not isinstance(self.draft, bool):
            raise TemplateValidationError("draft must be a boolean", field="draft")
        if not isinstance(self.definition, Mapping):
            raise TemplateValidationError("definition must be a mapping", field="definition")
        frozen_definition = freeze_value(clone_json_value(self.definition, field_name="definition"))
        parameters = _normalize_parameters(self.parameters)
        name_pattern = None if self.name_pattern is None else _normalize_name_pattern(self.name_pattern)

        if self.created is None and self.updated is None:
            created = updated = utc_now()
        elif self.created is None:
            created = updated = _coerce_timestamp(self.updated, field_name="updated")
        elif self.updated is None:
            created = updated = _coerce_timestamp(self.created, field_name="created")
        else:
            created = _coerce_timestamp(self.created, field_name="created")
            updated = _coerce_timestamp(self.updated, field_name="updated")
        if updated < created:
            raise TemplateValidationError("updated must not be earlier than created", field="updated")

        parameter_names = {parameter.name for parameter in parameters}
        used = validate_placeholder_references(
            frozen_definition, parameter_names, name_pattern=name_pattern
        )
        warnings = tuple(
            f"Template parameter {parameter.name!r} is not used in the definition or name pattern"
            for parameter in parameters
            if parameter.name not in used
        )
        computed_checksum = hashlib.sha256(canonical_json(frozen_definition).encode("utf-8")).hexdigest()
        if self.checksum is not None:
            if not isinstance(self.checksum, str) or SHA256_PATTERN.fullmatch(self.checksum) is None:
                raise TemplateValidationError(
                    "checksum must be a 64-character hexadecimal SHA-256 digest", field="checksum"
                )
            if self.checksum.casefold() != computed_checksum:
                raise TemplateValidationError(
                    "checksum does not match the canonical template definition",
                    field="checksum",
                    reason="checksum_mismatch",
                )
        for attr, value in (
            ("name", name), ("description", description), ("author", author),
            ("category", category), ("tags", tags), ("definition", frozen_definition),
            ("parameters", parameters), ("created", created), ("updated", updated),
            ("checksum", computed_checksum), ("name_pattern", name_pattern), ("_warnings", warnings),
        ):
            object.__setattr__(self, attr, value)

    @property
    def warnings(self) -> tuple[str, ...]:
        """Return non-fatal template validation warnings."""

        return self._warnings

    @property
    def validation_warnings(self) -> tuple[str, ...]:
        """Alias for :attr:`warnings`."""

        return self._warnings

    @property
    def parameter_map(self) -> Mapping[str, TemplateParameter]:
        """Return a read-only mapping of parameter names to definitions."""

        return MappingProxyType({parameter.name: parameter for parameter in self.parameters})

    @property
    def created_at(self) -> datetime:
        """Alias for :attr:`created`."""

        return self.created  # type: ignore[return-value]

    @property
    def updated_at(self) -> datetime:
        """Alias for :attr:`updated`."""

        return self.updated  # type: ignore[return-value]

    @property
    def is_prerelease(self) -> bool:
        """Return whether this template version has a prerelease suffix."""

        return is_prerelease(self.version)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkflowTemplate:
        """Build a validated workflow template from a mapping."""

        if not isinstance(data, Mapping):
            raise TemplateValidationError("template data must be a mapping")
        payload = dict(data)
        payload.pop("warnings", None)
        allowed = {
            "template_id", "name", "version", "definition", "description", "tags",
            "category", "author", "parameters", "created", "updated", "deprecated",
            "draft", "checksum", "name_pattern",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise TemplateValidationError(
                f"Unknown workflow template field: {unknown[0]}", reason="unknown_field"
            )
        try:
            return cls(**payload)
        except TypeError as exc:
            raise TemplateValidationError("Invalid workflow template fields") from exc

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the full template."""

        return {
            "template_id": self.template_id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "tags": list(self.tags),
            "category": self.category,
            "author": self.author,
            "parameters": [parameter.to_dict() for parameter in self.parameters],
            "definition": thaw_value(self.definition),
            "created": self.created.isoformat(timespec="microseconds"),  # type: ignore[union-attr]
            "updated": self.updated.isoformat(timespec="microseconds"),  # type: ignore[union-attr]
            "deprecated": self.deprecated,
            "draft": self.draft,
            "checksum": self.checksum,
            "name_pattern": self.name_pattern,
        }


Template = WorkflowTemplate

__all__ = [
    "MAX_DEFINITION_DEPTH", "MAX_DEFINITION_NODES", "MAX_DEFINITION_STRING_LENGTH",
    "MAX_PATTERN_LENGTH", "PARAMETER_NAME_PATTERN", "SEMVER_ISH_PATTERN",
    "TEMPLATE_ID_PATTERN", "ParameterType", "ParameterValidation", "Template",
    "TemplateParameter", "TemplateParameterValidation", "WorkflowTemplate",
    "canonical_json", "coerce_parameter_type", "coerce_parameter_value",
    "definition_checksum", "is_prerelease", "utc_now",
    "validate_placeholder_references", "version_sort_key",
]
