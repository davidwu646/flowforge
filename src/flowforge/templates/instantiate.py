"""Workflow template instantiation, substitution, and dry-run reporting."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from ._core import canonical_json, thaw_value
from .errors import (
    InstantiationLimitError,
    InstantiationValidationError,
    MissingParameterError,
    ParameterValidationError,
    TemplatePlaceholderError,
    TemplateValidationError,
)
from .models import (
    WorkflowTemplate,
    coerce_parameter_value,
    definition_checksum,
    validate_placeholder_references,
)

DEFAULT_MAX_DEPTH: Final = 64
DEFAULT_MAX_NODES: Final = 10_000
DEFAULT_MAX_STRING_LENGTH: Final = 100_000
DEFAULT_MAX_OUTPUT_BYTES: Final = 1_000_000
MAX_OPTION_DEPTH: Final = 256

_FULL_PARAM_PATTERN: Final = re.compile(
    r"^\{\{\s*param\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$"
)
_EMBEDDED_PARAM_PATTERN: Final = re.compile(
    r"\{\{\s*param\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}"
)
_ANY_TOKEN_PATTERN: Final = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)
_FULL_CREDENTIAL_PATTERN: Final = re.compile(
    r"^\{\{\s*credential:([^{}]+?)\s*\}\}$"
)
_CREDENTIAL_NAME_PATTERN: Final = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
_CREDENTIAL_FIELD_PATTERN: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")


def _has_control_characters(value: str) -> bool:
    return any(ord(character) < 32 or ord(character) == 127 for character in value)


def _validate_name_value(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise TemplateValidationError(f"{field_name} must be a string", field=field_name)
    normalized = value.strip()
    if not normalized or len(normalized) > 200 or "\x00" in normalized or _has_control_characters(normalized):
        raise TemplateValidationError(
            f"{field_name} must be a non-empty single-line string of at most 200 characters",
            field=field_name,
        )
    return normalized


def _validate_positive_limit(value: object, *, field_name: str, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise TemplateValidationError(
            f"{field_name} must be a positive integer", field=field_name, reason="invalid_limit"
        )
    if maximum is not None and value > maximum:
        raise TemplateValidationError(
            f"{field_name} must not exceed {maximum}",
            field=field_name,
            reason="invalid_limit",
        )
    return value


@dataclass(frozen=True, slots=True)
class InstantiationOptions:
    """Behavioral, naming, security, and traversal limits for instantiation."""

    coerce: bool = True
    dry_run: bool = False
    max_depth: int = DEFAULT_MAX_DEPTH
    max_nodes: int = DEFAULT_MAX_NODES
    max_string_length: int = DEFAULT_MAX_STRING_LENGTH
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    name: str | None = None
    name_pattern: str | None = None
    secret_credential_name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.coerce, bool):
            raise TemplateValidationError("coerce must be a boolean", field="coerce")
        if not isinstance(self.dry_run, bool):
            raise TemplateValidationError("dry_run must be a boolean", field="dry_run")
        _validate_positive_limit(self.max_depth, field_name="max_depth", maximum=MAX_OPTION_DEPTH)
        _validate_positive_limit(self.max_nodes, field_name="max_nodes")
        _validate_positive_limit(self.max_string_length, field_name="max_string_length")
        _validate_positive_limit(self.max_output_bytes, field_name="max_output_bytes")
        if self.name is not None:
            object.__setattr__(self, "name", _validate_name_value(self.name, field_name="name"))
        if self.name_pattern is not None:
            if (
                not isinstance(self.name_pattern, str)
                or not self.name_pattern.strip()
                or len(self.name_pattern) > 500
                or "\x00" in self.name_pattern
            ):
                raise TemplateValidationError(
                    "name_pattern must be a non-empty string of at most 500 characters",
                    field="name_pattern",
                )
        if self.secret_credential_name is not None:
            if (
                not isinstance(self.secret_credential_name, str)
                or _CREDENTIAL_NAME_PATTERN.fullmatch(self.secret_credential_name) is None
            ):
                raise TemplateValidationError(
                    "secret_credential_name is not a valid credential name",
                    field="secret_credential_name",
                )


class InstantiationResult(dict[str, Any]):
    """An instantiated definition dict carrying name, checksum, and dry-run metadata."""

    def __init__(
        self,
        definition: Mapping[str, Any],
        *,
        name: str,
        checksum: str,
        resolved_parameters: Mapping[str, Any],
        warnings: tuple[str, ...],
        dry_run: bool,
        template_id: str,
        version: str,
    ) -> None:
        super().__init__(thaw_value(definition))
        self.name = name
        self.checksum = checksum
        self.resolved_parameters = MappingProxyType(thaw_value(resolved_parameters))
        self.warnings = warnings
        self.dry_run = dry_run
        self.template_id = template_id
        self.version = version

    @property
    def definition(self) -> dict[str, Any]:
        """Return an independent mutable copy of the instantiated definition."""

        return thaw_value(self)

    def to_dict(self) -> dict[str, Any]:
        """Return the instantiated definition as a plain dict."""

        return self.definition

    def report(self) -> dict[str, Any]:
        """Return a detailed, secret-safe dry-run/instantiation report."""

        return {
            "dry_run": self.dry_run,
            "template_id": self.template_id,
            "version": self.version,
            "name": self.name,
            "checksum": self.checksum,
            "resolved_parameters": thaw_value(self.resolved_parameters),
            "warnings": list(self.warnings),
            "definition": self.definition,
        }


InstantiatedDefinition = InstantiationResult


def _coerce_options(options: InstantiationOptions | Mapping[str, Any] | None) -> InstantiationOptions:
    if options is None:
        return InstantiationOptions()
    if isinstance(options, InstantiationOptions):
        return options
    if isinstance(options, Mapping):
        try:
            return InstantiationOptions(**dict(options))
        except TypeError as exc:
            raise InstantiationValidationError("Unknown instantiation option") from exc
    raise InstantiationValidationError(
        "options must be InstantiationOptions, a mapping, or None"
    )


def _sanitize_credential_component(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", value)
    return cleaned or "template"


def _default_secret_credential_name(template_id: str) -> str:
    prefix = "flowforge_template_"
    component = _sanitize_credential_component(template_id)
    available = 64 - len(prefix)
    if len(component) > available:
        digest = hashlib.sha256(template_id.encode("utf-8")).hexdigest()[:8]
        component = f"{component[: available - len(digest) - 1]}_{digest}"
    return f"{prefix}{component}"


def _parse_credential_target(target: str, parameter_name: str) -> str:
    normalized = target.strip()
    name, separator, field_name = normalized.rpartition(".")
    if (
        not separator
        or _CREDENTIAL_NAME_PATTERN.fullmatch(name) is None
        or name.endswith(".")
        or ".." in name
        or _CREDENTIAL_FIELD_PATTERN.fullmatch(field_name) is None
    ):
        raise ParameterValidationError(
            parameter_name,
            f"Invalid credential reference for secret parameter {parameter_name!r}",
            expected_type="string",
            reason="invalid_credential_reference",
        )
    return f"{{{{credential:{name}.{field_name}}}}}"


def _secret_reference(
    template: WorkflowTemplate,
    parameter_name: str,
    value: Any,
    options: InstantiationOptions,
) -> str:
    if isinstance(value, str):
        candidate = value.strip()
        match = _FULL_CREDENTIAL_PATTERN.fullmatch(candidate)
        if match is not None:
            return _parse_credential_target(match.group(1), parameter_name)
        if candidate.startswith("credential:"):
            return _parse_credential_target(candidate[len("credential:") :], parameter_name)
        if candidate.startswith("{{credential:"):
            raise ParameterValidationError(
                parameter_name,
                f"Invalid credential reference for secret parameter {parameter_name!r}",
                expected_type="string",
                reason="invalid_credential_reference",
            )
    credential_name = options.secret_credential_name or _default_secret_credential_name(
        template.template_id
    )
    return f"{{{{credential:{credential_name}.{parameter_name}}}}}"


def _stringify_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(
        thaw_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _render_name_pattern(
    template: WorkflowTemplate,
    resolved: Mapping[str, Any],
    pattern: str,
) -> str:
    validate_placeholder_references({}, resolved.keys(), name_pattern=pattern)
    template_values = {
        "id": template.template_id,
        "name": template.name,
        "version": template.version,
    }

    def replace(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if inner.startswith("param."):
            name = inner[6:].strip()
            return _stringify_value(resolved[name])
        if inner.startswith("template."):
            variable = inner[9:].strip()
            return template_values[variable]
        return match.group(0)

    rendered = _ANY_TOKEN_PATTERN.sub(replace, pattern)
    if "{{param." in re.sub(_ANY_TOKEN_PATTERN, "", pattern):
        raise TemplatePlaceholderError(pattern, path="options.name_pattern", reason="malformed_placeholder")
    try:
        return _validate_name_value(rendered, field_name="generated name")
    except TemplateValidationError as exc:
        raise InstantiationValidationError(
            str(exc), reason=exc.reason, details=exc.details
        ) from exc


def _generated_name(
    template: WorkflowTemplate,
    resolved: Mapping[str, Any],
    options: InstantiationOptions,
) -> str:
    if options.name is not None:
        return options.name
    pattern = (
        options.name_pattern
        if options.name_pattern is not None
        else template.name_pattern
        if template.name_pattern is not None
        else "{{template.name}}"
    )
    return _render_name_pattern(template, resolved, pattern)


class _Substituter:
    def __init__(
        self,
        template: WorkflowTemplate,
        resolved: Mapping[str, Any],
        options: InstantiationOptions,
    ) -> None:
        self.template = template
        self.resolved = resolved
        self.options = options
        self.nodes = 0

    def _count_node(self) -> None:
        self.nodes += 1
        if self.nodes > self.options.max_nodes:
            raise InstantiationLimitError(
                "max_nodes", maximum=self.options.max_nodes, actual=self.nodes
            )

    def _check_depth(self, depth: int) -> None:
        if depth > self.options.max_depth:
            raise InstantiationLimitError(
                "max_depth", maximum=self.options.max_depth, actual=depth
            )

    def _check_string(self, value: str) -> str:
        if len(value) > self.options.max_string_length:
            raise InstantiationLimitError(
                "max_string_length",
                maximum=self.options.max_string_length,
                actual=len(value),
            )
        return value

    def native(self, value: Any, depth: int) -> Any:
        """Copy a resolved native value while applying all result limits."""

        self._count_node()
        if isinstance(value, Mapping):
            self._check_depth(depth)
            return {key: self.native(item, depth + 1) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            self._check_depth(depth)
            return [self.native(item, depth + 1) for item in value]
        if isinstance(value, str):
            return self._check_string(value)
        return value

    def template_value(self, value: Any, depth: int) -> Any:
        """Substitute placeholders through one frozen template definition."""

        self._count_node()
        if isinstance(value, Mapping):
            self._check_depth(depth)
            return {
                key: self.template_value(item, depth + 1)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            self._check_depth(depth)
            return [self.template_value(item, depth + 1) for item in value]
        if isinstance(value, str):
            full = _FULL_PARAM_PATTERN.fullmatch(value)
            if full is not None:
                return self.native(self.resolved[full.group(1)], depth + 1)

            def replace(match: re.Match[str]) -> str:
                name = match.group(1)
                if name not in self.resolved:
                    raise TemplatePlaceholderError(match.group(0))
                return _stringify_value(self.resolved[name])

            rendered = _EMBEDDED_PARAM_PATTERN.sub(replace, value)
            if "{{param." in _EMBEDDED_PARAM_PATTERN.sub("", value):
                raise TemplatePlaceholderError(value, reason="malformed_placeholder")
            return self._check_string(rendered)
        return value


def instantiate(
    template: WorkflowTemplate,
    values: Mapping[str, Any] | None = None,
    options: InstantiationOptions | Mapping[str, Any] | None = None,
) -> InstantiationResult:
    """Instantiate a workflow template into a dict-compatible result with metadata."""

    if not isinstance(template, WorkflowTemplate):
        raise InstantiationValidationError("template must be a WorkflowTemplate")
    if values is None:
        supplied: dict[str, Any] = {}
    elif isinstance(values, Mapping):
        supplied = dict(values)
    else:
        raise InstantiationValidationError("values must be a mapping or None")
    resolved_options = _coerce_options(options)
    parameter_map = template.parameter_map
    for key in supplied:
        if not isinstance(key, str) or key not in parameter_map:
            raise ParameterValidationError(
                str(key),
                f"Unknown template parameter {key!r}",
                reason="unknown_parameter",
            )

    resolved: dict[str, Any] = {}
    warnings = list(template.warnings)
    if template.deprecated:
        warnings.append(
            f"Workflow template {template.template_id!r} version {template.version!r} is deprecated"
        )
    for parameter in template.parameters:
        if parameter.name in supplied and supplied[parameter.name] is not None:
            raw_value = supplied[parameter.name]
        elif parameter.has_default:
            raw_value = thaw_value(parameter.default)
        elif not parameter.required:
            resolved[parameter.name] = None
            continue
        else:
            raise MissingParameterError(parameter.name, expected_type=parameter.type.value)
        validated = coerce_parameter_value(parameter, raw_value, coerce=resolved_options.coerce)
        if parameter.secret:
            reference = _secret_reference(
                template, parameter.name, validated, resolved_options
            )
            resolved[parameter.name] = reference
            warnings.append(
                f"Secret parameter {parameter.name!r} was replaced with credential reference {reference!r}"
            )
        else:
            resolved[parameter.name] = validated

    substituter = _Substituter(template, resolved, resolved_options)
    definition = substituter.template_value(template.definition, 0)
    name = _generated_name(template, resolved, resolved_options)
    checksum = definition_checksum(definition)
    output_bytes = len(canonical_json(definition).encode("utf-8"))
    if output_bytes > resolved_options.max_output_bytes:
        raise InstantiationLimitError(
            "max_output_bytes",
            maximum=resolved_options.max_output_bytes,
            actual=output_bytes,
        )
    return InstantiationResult(
        definition,
        name=name,
        checksum=checksum,
        resolved_parameters=resolved,
        warnings=tuple(warnings),
        dry_run=resolved_options.dry_run,
        template_id=template.template_id,
        version=template.version,
    )


def instantiate_definition(
    template: WorkflowTemplate,
    values: Mapping[str, Any] | None = None,
    options: InstantiationOptions | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Instantiate a template and return only a plain definition dict."""

    return instantiate(template, values, options).definition


__all__ = [
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_NODES",
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DEFAULT_MAX_STRING_LENGTH",
    "InstantiatedDefinition",
    "InstantiationOptions",
    "InstantiationResult",
    "instantiate",
    "instantiate_definition",
]
