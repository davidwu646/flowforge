"""Typed configuration schemas and resolution for FlowForge plugins.

The module provides declarative configuration fields, schema validation with
aggregated field errors, immutable resolved values, and environment-variable
overrides.

Type rules are intentionally strict:

* ``integer`` accepts only ``int`` values and rejects ``bool``.
* ``number`` accepts ``int`` and finite ``float`` values, but rejects ``bool``.
* ``boolean`` accepts only ``bool`` values.
* ``string_list`` accepts only ``list`` objects containing strings.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from .errors import PluginError

ConfigFieldType = Literal[
    "string",
    "integer",
    "number",
    "boolean",
    "string_list",
]
CONFIG_FIELD_TYPES: frozenset[str] = frozenset(
    {"string", "integer", "number", "boolean", "string_list"}
)
SECRET_MASK = "***"

_TRUE_VALUES = frozenset({"true", "1", "yes"})
_FALSE_VALUES = frozenset({"false", "0", "no"})


@dataclass(frozen=True, slots=True)
class ConfigField:
    """Declare one typed field in a plugin configuration schema.

    Args:
        name: Field name used as the configuration key and environment suffix.
        type: One of ``string``, ``integer``, ``number``, ``boolean``, or
            ``string_list``. ``integer`` accepts only ``int`` values and never
            ``bool``. ``number`` accepts both ``int`` and finite ``float``
            values, but never ``bool``. ``string_list`` accepts a list of
            strings.
        required: Whether the field must be supplied by explicit configuration
            or an environment variable. Required fields cannot declare a
            default.
        default: Value used when an optional field is not supplied. ``None``
            means no default value is declared.
        description: Human-readable description of the field.
        secret: Whether values must be masked in ``as_dict`` and ``repr``.
        min: Minimum numeric value for ``integer`` and ``number`` fields.
        max: Maximum numeric value for ``integer`` and ``number`` fields.
        choices: Allowed string values for ``string`` fields. Cannot be
            combined with ``secret=True``.
        max_length: Maximum string length for ``string`` fields.
    """

    name: str
    type: ConfigFieldType
    required: bool = False
    default: Any = None
    description: str = ""
    secret: bool = False
    min: int | float | None = None
    max: int | float | None = None
    choices: Iterable[str] | None = None
    max_length: int | None = None

    @property
    def field_type(self) -> ConfigFieldType:
        """Return the declared field type."""

        return self.type


@dataclass(frozen=True, slots=True)
class ConfigFieldError:
    """Represent one structured configuration validation failure."""

    field: str
    reason: str
    message: str

    @property
    def code(self) -> str:
        """Return the machine-readable failure reason."""

        return self.reason

    def to_dict(self) -> dict[str, str]:
        """Return a JSON-compatible representation of the field error."""

        return {
            "field": self.field,
            "reason": self.reason,
            "message": self.message,
        }


class PluginConfigError(PluginError, ValueError):
    """Raised when plugin configuration fails validation or resolution."""

    code = "PLUGIN_CONFIG_ERROR"

    def __init__(
        self,
        message: str,
        *,
        errors: Iterable[ConfigFieldError] = (),
        details: Mapping[str, Any] | None = None,
    ) -> None:
        error_list = list(errors)
        self.errors: list[ConfigFieldError] = error_list
        self.field: str | None = None
        self.reason: str | None = None
        merged: dict[str, Any] = dict(details) if details is not None else {}
        if error_list:
            merged["errors"] = [error.to_dict() for error in error_list]
            if len(error_list) == 1:
                self.field = error_list[0].field
                self.reason = error_list[0].reason
                merged["field"] = self.field
                merged["reason"] = self.reason
        super().__init__(message, details=merged)

    @property
    def field_errors(self) -> list[ConfigFieldError]:
        """Return the structured field errors associated with this failure."""

        return self.errors


class PluginConfigSchemaError(PluginConfigError):
    """Raised when a plugin configuration schema declaration is invalid."""

    code = "PLUGIN_CONFIG_SCHEMA_ERROR"


class PluginConfigMissingError(PluginConfigError, KeyError):
    """Raised when a required resolved value is requested by name."""

    code = "PLUGIN_CONFIG_MISSING"

    def __str__(self) -> str:
        return self.message


def _format_errors(errors: list[ConfigFieldError], *, prefix: str) -> str:
    if len(errors) == 1:
        return errors[0].message
    joined = "; ".join(error.message for error in errors)
    return f"{prefix} with {len(errors)} errors: {joined}"


def _is_finite_number(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _normalize_choices(
    choices: object,
) -> tuple[tuple[str, ...] | None, bool]:
    if choices is None:
        return None, True
    if isinstance(choices, (str, bytes, bytearray, Mapping)):
        return None, False
    try:
        items = tuple(choices)  # type: ignore[arg-type]
    except TypeError:
        return None, False
    if not items or any(not isinstance(item, str) for item in items):
        return None, False
    return items, True


def _validate_field_value(
    field: ConfigField,
    value: object,
    choices: tuple[str, ...] | None,
) -> ConfigFieldError | None:
    name = field.name
    if field.type == "string":
        if not isinstance(value, str):
            return ConfigFieldError(
                name,
                "invalid_type",
                f"Config field {name!r} must be a string, got "
                f"{type(value).__name__}",
            )
        if choices is not None and value not in choices:
            return ConfigFieldError(
                name,
                "choices",
                f"Config field {name!r} must be one of {list(choices)!r}",
            )
        if field.max_length is not None and len(value) > field.max_length:
            return ConfigFieldError(
                name,
                "max_length",
                f"Config field {name!r} must be at most "
                f"{field.max_length} characters long",
            )
        return None

    if field.type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return ConfigFieldError(
                name,
                "invalid_type",
                f"Config field {name!r} must be an integer, got "
                f"{type(value).__name__}",
            )
        if field.min is not None and value < field.min:
            return ConfigFieldError(
                name,
                "min",
                f"Config field {name!r} must be >= {field.min!r}",
            )
        if field.max is not None and value > field.max:
            return ConfigFieldError(
                name,
                "max",
                f"Config field {name!r} must be <= {field.max!r}",
            )
        return None

    if field.type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return ConfigFieldError(
                name,
                "invalid_type",
                f"Config field {name!r} must be a number, got "
                f"{type(value).__name__}",
            )
        if isinstance(value, float) and not math.isfinite(value):
            return ConfigFieldError(
                name,
                "invalid_type",
                f"Config field {name!r} must be a finite number",
            )
        if field.min is not None and value < field.min:
            return ConfigFieldError(
                name,
                "min",
                f"Config field {name!r} must be >= {field.min!r}",
            )
        if field.max is not None and value > field.max:
            return ConfigFieldError(
                name,
                "max",
                f"Config field {name!r} must be <= {field.max!r}",
            )
        return None

    if field.type == "boolean":
        if not isinstance(value, bool):
            return ConfigFieldError(
                name,
                "invalid_type",
                f"Config field {name!r} must be a boolean, got "
                f"{type(value).__name__}",
            )
        return None

    if field.type == "string_list":
        if not isinstance(value, list):
            return ConfigFieldError(
                name,
                "invalid_type",
                f"Config field {name!r} must be a list of strings, got "
                f"{type(value).__name__}",
            )
        if any(not isinstance(item, str) for item in value):
            return ConfigFieldError(
                name,
                "invalid_type",
                f"Config field {name!r} must contain strings only",
            )
        return None

    return ConfigFieldError(
        name,
        "invalid_type",
        f"Config field {name!r} declares unsupported type {field.type!r}",
    )


def _validate_declaration(
    field: ConfigField,
    *,
    index: int,
) -> tuple[list[ConfigFieldError], tuple[str, ...] | None]:
    errors: list[ConfigFieldError] = []
    name_is_valid = (
        isinstance(field.name, str)
        and bool(field.name)
        and field.name.strip() == field.name
        and not any(character.isspace() for character in field.name)
    )
    display_name = field.name if name_is_valid else f"fields[{index}]"
    if not name_is_valid:
        errors.append(
            ConfigFieldError(
                display_name,
                "invalid_name",
                f"Config field at index {index} must have a non-empty name "
                "without whitespace",
            )
        )

    if not isinstance(field.required, bool):
        errors.append(
            ConfigFieldError(
                display_name,
                "invalid_declaration",
                f"Config field {display_name!r} required flag must be a boolean",
            )
        )
    if not isinstance(field.secret, bool):
        errors.append(
            ConfigFieldError(
                display_name,
                "invalid_declaration",
                f"Config field {display_name!r} secret flag must be a boolean",
            )
        )
    if not isinstance(field.description, str):
        errors.append(
            ConfigFieldError(
                display_name,
                "invalid_declaration",
                f"Config field {display_name!r} description must be a string",
            )
        )

    type_is_valid = (
        isinstance(field.type, str) and field.type in CONFIG_FIELD_TYPES
    )
    if not type_is_valid:
        errors.append(
            ConfigFieldError(
                display_name,
                "invalid_type",
                f"Config field {display_name!r} declares unsupported type "
                f"{field.type!r}; expected one of "
                f"{', '.join(sorted(CONFIG_FIELD_TYPES))}",
            )
        )
        return errors, None

    if field.required and field.default is not None:
        errors.append(
            ConfigFieldError(
                display_name,
                "invalid_default",
                f"Required config field {display_name!r} cannot declare a default",
            )
        )

    constraints_valid = True
    if field.min is not None or field.max is not None:
        if field.type not in {"integer", "number"}:
            errors.append(
                ConfigFieldError(
                    display_name,
                    "invalid_constraint",
                    f"Config field {display_name!r} can use min/max only with "
                    "integer or number types",
                )
            )
            constraints_valid = False
        else:
            min_valid = field.min is None or _is_finite_number(field.min)
            max_valid = field.max is None or _is_finite_number(field.max)
            if not min_valid:
                errors.append(
                    ConfigFieldError(
                        display_name,
                        "invalid_constraint",
                        f"Config field {display_name!r} min must be a finite "
                        "number",
                    )
                )
                constraints_valid = False
            if not max_valid:
                errors.append(
                    ConfigFieldError(
                        display_name,
                        "invalid_constraint",
                        f"Config field {display_name!r} max must be a finite "
                        "number",
                    )
                )
                constraints_valid = False
            if (
                min_valid
                and max_valid
                and field.min is not None
                and field.max is not None
                and field.min > field.max
            ):
                errors.append(
                    ConfigFieldError(
                        display_name,
                        "invalid_range",
                        f"Config field {display_name!r} declares min greater "
                        "than max",
                    )
                )
                constraints_valid = False

    choices: tuple[str, ...] | None = None
    if field.choices is not None:
        if field.secret:
            errors.append(
                ConfigFieldError(
                    display_name,
                    "secret_choices_conflict",
                    f"Config field {display_name!r} cannot declare both "
                    "secret=True and choices",
                )
            )
            constraints_valid = False
        if field.type != "string":
            errors.append(
                ConfigFieldError(
                    display_name,
                    "invalid_constraint",
                    f"Config field {display_name!r} can use choices only with "
                    "the string type",
                )
            )
            constraints_valid = False
        else:
            normalized, choices_valid = _normalize_choices(field.choices)
            if not choices_valid:
                errors.append(
                    ConfigFieldError(
                        display_name,
                        "invalid_constraint",
                        f"Config field {display_name!r} choices must be a "
                        "non-empty collection of strings",
                    )
                )
                constraints_valid = False
            else:
                choices = normalized

    if field.max_length is not None:
        if field.type != "string":
            errors.append(
                ConfigFieldError(
                    display_name,
                    "invalid_constraint",
                    f"Config field {display_name!r} can use max_length only "
                    "with the string type",
                )
            )
            constraints_valid = False
        elif (
            isinstance(field.max_length, bool)
            or not isinstance(field.max_length, int)
            or field.max_length < 0
        ):
            errors.append(
                ConfigFieldError(
                    display_name,
                    "invalid_constraint",
                    f"Config field {display_name!r} max_length must be a "
                    "non-negative integer",
                )
            )
            constraints_valid = False

    if (
        field.default is not None
        and constraints_valid
        and not (field.required and field.default is not None)
    ):
        default_error = _validate_field_value(field, field.default, choices)
        if default_error is not None:
            errors.append(
                ConfigFieldError(
                    display_name,
                    "invalid_default",
                    f"Invalid default for config field {display_name!r}: "
                    f"{default_error.message}",
                )
            )

    return errors, choices


def _environment_variable_name(prefix: str, field_name: str) -> str:
    def normalize(component: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "_", component).strip("_").upper()

    normalized_prefix = normalize(prefix)
    normalized_field = normalize(field_name)
    if normalized_prefix:
        return f"{normalized_prefix}_{normalized_field}"
    return normalized_field


def _parse_environment_value(
    field: ConfigField,
    raw_value: str,
    environment_name: str,
) -> tuple[object | None, ConfigFieldError | None]:
    if field.type == "string":
        return raw_value, None

    if field.type == "string_list":
        stripped = raw_value.strip()
        if stripped == "":
            return [], None
        return [item.strip() for item in raw_value.split(",")], None

    if field.type == "boolean":
        token = raw_value.strip().lower()
        if token in _TRUE_VALUES:
            return True, None
        if token in _FALSE_VALUES:
            return False, None
        return None, ConfigFieldError(
            field.name,
            "invalid_boolean",
            f"Environment variable {environment_name!r} for Boolean config "
            f"field {field.name!r} must be one of true/false/1/0/yes/no",
        )

    token = raw_value.strip()
    if field.type == "integer":
        try:
            return int(token), None
        except ValueError:
            return None, ConfigFieldError(
                field.name,
                "invalid_integer",
                f"Environment variable {environment_name!r} for integer "
                f"config field {field.name!r} cannot be parsed as an integer",
            )

    if field.type == "number":
        try:
            parsed = float(token)
        except ValueError:
            return None, ConfigFieldError(
                field.name,
                "invalid_number",
                f"Environment variable {environment_name!r} for number "
                f"config field {field.name!r} cannot be parsed as a number",
            )
        if not math.isfinite(parsed):
            return None, ConfigFieldError(
                field.name,
                "invalid_number",
                f"Environment variable {environment_name!r} for number "
                f"config field {field.name!r} must be finite",
            )
        return parsed, None

    return None, ConfigFieldError(
        field.name,
        "invalid_type",
        f"Config field {field.name!r} declares unsupported type {field.type!r}",
    )


class PluginConfigSchema:
    """Validate plugin configuration mappings and apply defaults.

    A schema validates every field before raising, aggregating all failures
    into a single :class:`PluginConfigError`. Unknown keys, missing required
    values, strict type mismatches, and constraint violations are all reported
    as :class:`ConfigFieldError` entries.
    """

    def __init__(
        self,
        fields: (
            Iterable[ConfigField]
            | Mapping[str, ConfigField]
            | ConfigField
            | None
        ) = None,
    ) -> None:
        declaration_errors: list[ConfigFieldError] = []
        entries: list[object] = []

        if fields is None:
            entries = []
        elif isinstance(fields, ConfigField):
            entries = [fields]
        elif isinstance(fields, Mapping):
            for key, value in fields.items():
                if (
                    isinstance(value, ConfigField)
                    and isinstance(key, str)
                    and key != value.name
                ):
                    declaration_errors.append(
                        ConfigFieldError(
                            key,
                            "field_name_mismatch",
                            f"Schema mapping key {key!r} does not match field "
                            f"name {value.name!r}",
                        )
                    )
                entries.append(value)
        else:
            try:
                entries = list(fields)
            except TypeError as exc:
                declaration_errors.append(
                    ConfigFieldError(
                        "fields",
                        "invalid_type",
                        "Plugin config schema fields must be an iterable of "
                        "ConfigField objects",
                    )
                )
                raise PluginConfigSchemaError(
                    _format_errors(
                        declaration_errors,
                        prefix="Invalid plugin config schema",
                    ),
                    errors=declaration_errors,
                ) from exc

        validated_fields: list[ConfigField] = []
        choices_by_name: dict[str, tuple[str, ...] | None] = {}
        seen_names: set[str] = set()

        for index, entry in enumerate(entries):
            if not isinstance(entry, ConfigField):
                declaration_errors.append(
                    ConfigFieldError(
                        f"fields[{index}]",
                        "invalid_type",
                        f"Config field at index {index} must be a ConfigField "
                        f"instance, got {type(entry).__name__}",
                    )
                )
                continue

            field_errors, normalized_choices = _validate_declaration(
                entry,
                index=index,
            )
            declaration_errors.extend(field_errors)
            if isinstance(entry.name, str) and entry.name:
                if entry.name in seen_names:
                    declaration_errors.append(
                        ConfigFieldError(
                            entry.name,
                            "duplicate_field",
                            f"Duplicate config field name {entry.name!r}",
                        )
                    )
                else:
                    seen_names.add(entry.name)
                choices_by_name[entry.name] = normalized_choices
            validated_fields.append(entry)

        if declaration_errors:
            raise PluginConfigSchemaError(
                _format_errors(
                    declaration_errors,
                    prefix="Invalid plugin config schema",
                ),
                errors=declaration_errors,
            )

        self._fields = tuple(validated_fields)
        self._by_name: Mapping[str, ConfigField] = MappingProxyType(
            {field.name: field for field in self._fields}
        )
        self._choices: Mapping[str, tuple[str, ...] | None] = MappingProxyType(
            choices_by_name
        )

    @property
    def fields(self) -> tuple[ConfigField, ...]:
        """Return the declared fields in schema order."""

        return self._fields

    @property
    def field_names(self) -> tuple[str, ...]:
        """Return declared field names in schema order."""

        return tuple(field.name for field in self._fields)

    @property
    def secret_fields(self) -> frozenset[str]:
        """Return the names of fields marked as secret."""

        return frozenset(field.name for field in self._fields if field.secret)

    def __len__(self) -> int:
        return len(self._fields)

    def __iter__(self) -> Iterator[ConfigField]:
        return iter(self._fields)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._by_name

    def __getitem__(self, name: str) -> ConfigField:
        return self._by_name[name]

    def get_field(self, name: str) -> ConfigField | None:
        """Return the declared field with ``name``, or ``None`` if absent."""

        return self._by_name.get(name)

    def validate(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        prefix: str | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> ResolvedPluginConfig:
        """Validate explicit configuration, optionally merging environment values.

        Explicit values always take precedence over environment variables.
        When ``prefix`` and ``environ`` are omitted, only explicit values and
        defaults are resolved.
        """

        return self.resolve(config, prefix=prefix, environ=environ)

    def resolve(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        prefix: str | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> ResolvedPluginConfig:
        """Resolve configuration with precedence: explicit, environment, default.

        Args:
            config: Explicit configuration mapping. If ``None``, no explicit
                values are supplied.
            prefix: Environment variable prefix (for example ``APP`` produces
                ``APP_FIELD_NAME``). Environment values are ignored when this
                is ``None``.
            environ: Environment mapping. Defaults to ``os.environ`` when a
                prefix is provided and ``environ`` is ``None``.

        Raises:
            PluginConfigError: If one or more fields fail validation. Every
                detected field error is included in ``error.errors``.
        """

        if config is None:
            explicit: Mapping[str, Any] = {}
        elif isinstance(config, Mapping):
            explicit = config
        else:
            error = ConfigFieldError(
                "config",
                "invalid_type",
                f"Plugin configuration must be a mapping, got "
                f"{type(config).__name__}",
            )
            raise PluginConfigError(
                error.message,
                errors=(error,),
            )

        if prefix is not None and not isinstance(prefix, str):
            error = ConfigFieldError(
                "prefix",
                "invalid_type",
                f"Environment variable prefix must be a string, got "
                f"{type(prefix).__name__}",
            )
            raise PluginConfigError(error.message, errors=(error,))

        if environ is not None and not isinstance(environ, Mapping):
            error = ConfigFieldError(
                "environ",
                "invalid_type",
                f"Environment mapping must be a mapping, got "
                f"{type(environ).__name__}",
            )
            raise PluginConfigError(error.message, errors=(error,))

        environment = (
            os.environ
            if prefix is not None and environ is None
            else environ
        )
        errors: list[ConfigFieldError] = []

        unknown_names: list[str] = []
        for key in explicit:
            if not isinstance(key, str):
                errors.append(
                    ConfigFieldError(
                        repr(key),
                        "invalid_field_name",
                        "Plugin configuration field names must be strings, got "
                        f"{type(key).__name__}",
                    )
                )
            elif key not in self._by_name:
                unknown_names.append(key)
        for name in sorted(unknown_names):
            errors.append(
                ConfigFieldError(
                    name,
                    "unknown_field",
                    f"Unknown config field {name!r}",
                )
            )

        resolved_values: dict[str, Any] = {}
        for field in self._fields:
            candidate: object
            if field.name in explicit:
                candidate = explicit[field.name]
            elif environment is not None and prefix is not None:
                environment_name = _environment_variable_name(prefix, field.name)
                if environment_name in environment:
                    raw_value = environment[environment_name]
                    if not isinstance(raw_value, str):
                        errors.append(
                            ConfigFieldError(
                                field.name,
                                "invalid_type",
                                f"Environment variable {environment_name!r} "
                                "must be a string",
                            )
                        )
                        continue
                    candidate, parse_error = _parse_environment_value(
                        field,
                        raw_value,
                        environment_name,
                    )
                    if parse_error is not None:
                        errors.append(parse_error)
                        continue
                    if candidate is None:
                        continue
                elif field.required:
                    errors.append(
                        ConfigFieldError(
                            field.name,
                            "missing",
                            f"Missing required config field {field.name!r}",
                        )
                    )
                    continue
                elif field.default is not None:
                    candidate = field.default
                else:
                    continue
            elif field.required:
                errors.append(
                    ConfigFieldError(
                        field.name,
                        "missing",
                        f"Missing required config field {field.name!r}",
                    )
                )
                continue
            elif field.default is not None:
                candidate = field.default
            else:
                continue

            field_error = _validate_field_value(
                field,
                candidate,
                self._choices[field.name],
            )
            if field_error is not None:
                errors.append(field_error)
                continue
            if isinstance(candidate, list):
                resolved_values[field.name] = tuple(candidate)
            else:
                resolved_values[field.name] = candidate

        if errors:
            raise PluginConfigError(
                _format_errors(
                    errors,
                    prefix="Plugin configuration validation failed",
                ),
                errors=errors,
            )

        return ResolvedPluginConfig(
            resolved_values,
            secret_fields=self.secret_fields,
            field_names=self.field_names,
        )

    def from_env(
        self,
        prefix: str,
        environ: Mapping[str, str] | None = None,
        explicit: Mapping[str, Any] | None = None,
        *,
        config: Mapping[str, Any] | None = None,
    ) -> ResolvedPluginConfig:
        """Resolve this schema from environment variables and explicit values."""

        return _from_env(
            self,
            prefix,
            environ,
            explicit,
            config=config,
        )


class ResolvedPluginConfig:
    """Immutable resolved plugin configuration values.

    String-list values are stored internally as tuples and returned as fresh
    lists by ``get`` and ``as_dict`` so external mutation cannot alter the
    resolved configuration.
    """

    __slots__ = ("_values", "_secret_fields", "_field_names")

    def __init__(
        self,
        values: Mapping[str, Any],
        *,
        secret_fields: Iterable[str] = (),
        field_names: Iterable[str] | None = None,
    ) -> None:
        if not isinstance(values, Mapping):
            raise TypeError("ResolvedPluginConfig values must be a mapping")
        stored: dict[str, Any] = {}
        for name, value in values.items():
            if isinstance(value, list):
                stored[name] = tuple(value)
            else:
                stored[name] = value
        object.__setattr__(self, "_values", MappingProxyType(stored))
        object.__setattr__(self, "_secret_fields", frozenset(secret_fields))
        object.__setattr__(
            self,
            "_field_names",
            tuple(field_names) if field_names is not None else tuple(stored),
        )

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("ResolvedPluginConfig is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("ResolvedPluginConfig is immutable")

    @property
    def field_names(self) -> tuple[str, ...]:
        """Return resolved field names in schema order."""

        return self._field_names

    @property
    def secret_fields(self) -> frozenset[str]:
        """Return names of fields whose values are considered secret."""

        return self._secret_fields

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._values

    def __getitem__(self, name: str) -> Any:
        return self.require(name)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ResolvedPluginConfig):
            return NotImplemented
        return (
            self._values == other._values
            and self._secret_fields == other._secret_fields
        )

    def _public_value(self, value: Any) -> Any:
        if isinstance(value, tuple):
            return list(value)
        return value

    def get(self, name: str, default: Any = None) -> Any:
        """Return the resolved value for ``name``, or ``default`` if absent."""

        if name not in self._values:
            return default
        return self._public_value(self._values[name])

    def require(self, name: str) -> Any:
        """Return the resolved value for ``name`` or raise if it is absent."""

        if name not in self._values:
            error = ConfigFieldError(
                name,
                "missing",
                f"Plugin config field {name!r} is not set",
            )
            raise PluginConfigMissingError(error.message, errors=(error,))
        return self._public_value(self._values[name])

    def as_dict(self, *, include_secrets: bool = False) -> dict[str, Any]:
        """Return a copy of the resolved values as a dictionary.

        Secret fields are replaced with :data:`SECRET_MASK` unless
        ``include_secrets=True`` is passed. Returned lists are copies.
        """

        result: dict[str, Any] = {}
        for name, value in self._values.items():
            if not include_secrets and name in self._secret_fields:
                result[name] = SECRET_MASK
            else:
                result[name] = self._public_value(value)
        return result

    def __repr__(self) -> str:
        displayed = self.as_dict(include_secrets=False)
        items = ", ".join(
            f"{name!r}: {value!r}" for name, value in displayed.items()
        )
        return f"{type(self).__name__}({{{items}}})"

    @classmethod
    def from_env(
        cls,
        schema: PluginConfigSchema,
        prefix: str,
        environ: Mapping[str, str] | None = None,
        explicit: Mapping[str, Any] | None = None,
        *,
        config: Mapping[str, Any] | None = None,
    ) -> ResolvedPluginConfig:
        """Resolve configuration from environment variables."""

        resolved = _from_env(
            schema,
            prefix,
            environ,
            explicit,
            config=config,
        )
        if isinstance(resolved, cls):
            return resolved
        return cls(
            resolved.as_dict(include_secrets=True),
            secret_fields=resolved.secret_fields,
            field_names=resolved.field_names,
        )


def _from_env(
    schema: PluginConfigSchema,
    prefix: str,
    environ: Mapping[str, str] | None,
    explicit: Mapping[str, Any] | None,
    *,
    config: Mapping[str, Any] | None,
) -> ResolvedPluginConfig:
    if not isinstance(schema, PluginConfigSchema):
        error = ConfigFieldError(
            "schema",
            "invalid_type",
            f"schema must be a PluginConfigSchema, got {type(schema).__name__}",
        )
        raise PluginConfigError(error.message, errors=(error,))
    if explicit is not None and config is not None:
        error = ConfigFieldError(
            "explicit",
            "invalid_argument",
            "Specify only one of explicit or config",
        )
        raise PluginConfigError(error.message, errors=(error,))

    environment = os.environ if environ is None else environ
    explicit_config = explicit if explicit is not None else config
    return schema.resolve(
        explicit_config,
        prefix=prefix,
        environ=environment,
    )


def from_env(
    schema: PluginConfigSchema,
    prefix: str,
    environ: Mapping[str, str] | None = None,
    explicit: Mapping[str, Any] | None = None,
    *,
    config: Mapping[str, Any] | None = None,
) -> ResolvedPluginConfig:
    """Resolve plugin configuration from environment variables.

    Values are read from ``PREFIX_FIELD_NAME`` environment variables. The
    prefix and field names are upper-cased and non-alphanumeric characters are
    normalized to underscores. Explicit configuration takes precedence over
    environment values, while environment values take precedence over field
    defaults.

    Environment parsing supports case-insensitive ``true``/``false``,
    ``1``/``0``, and ``yes``/``no`` for booleans, comma-separated strings for
    ``string_list`` fields, and decimal parsing for numeric fields. Parse and
    constraint failures are aggregated into one :class:`PluginConfigError`.

    Args:
        schema: Schema used to interpret fields and validate values.
        prefix: Prefix for environment variable names.
        environ: Environment mapping. Defaults to ``os.environ``.
        explicit: Optional explicit configuration mapping. Takes precedence
            over environment variables.
        config: Alias for ``explicit``.

    Returns:
        The immutable resolved configuration.
    """

    return _from_env(schema, prefix, environ, explicit, config=config)


__all__ = [
    "CONFIG_FIELD_TYPES",
    "SECRET_MASK",
    "ConfigField",
    "ConfigFieldError",
    "ConfigFieldType",
    "PluginConfigError",
    "PluginConfigMissingError",
    "PluginConfigSchema",
    "PluginConfigSchemaError",
    "ResolvedPluginConfig",
    "from_env",
]
