"""Structural validation for OpenAPI 3.1 documents."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .models import HTTP_METHODS_ORDER

_PARAMETER_LOCATIONS = frozenset({"path", "query", "header", "cookie"})
_SEVERITY_ORDER = {"error": 0, "warning": 1}


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """One structural OpenAPI document issue with a JSON Pointer path."""

    severity: str
    path: str
    message: str

    def __post_init__(self) -> None:
        if self.severity not in _SEVERITY_ORDER:
            raise ValueError(f"unsupported issue severity: {self.severity!r}")

    def to_dict(self) -> dict[str, str]:
        return {
            "severity": self.severity,
            "path": self.path,
            "message": self.message,
        }


OpenApiIssue = ValidationIssue
DocumentIssue = ValidationIssue


def _escape(token: object) -> str:
    return str(token).replace("~", "~0").replace("/", "~1")


def _pointer(*tokens: object) -> str:
    if not tokens:
        return ""
    return "/" + "/".join(_escape(token) for token in tokens)


def _valid_status(status: object) -> bool:
    if isinstance(status, bool):
        return False
    if isinstance(status, int):
        return 100 <= status <= 599
    if not isinstance(status, str):
        return False
    if status == "default":
        return True
    return len(status) == 3 and status.isdigit() and 100 <= int(status) <= 599


def _security_schemes(document: Mapping[str, Any], issues: list[ValidationIssue]) -> Mapping[str, Any]:
    components = document.get("components")
    if components is None:
        return {}
    if not isinstance(components, Mapping):
        issues.append(
            ValidationIssue("error", "/components", "components must be an object")
        )
        return {}
    schemes = components.get("securitySchemes")
    if schemes is None:
        return {}
    if not isinstance(schemes, Mapping):
        issues.append(
            ValidationIssue(
                "error",
                "/components/securitySchemes",
                "components.securitySchemes must be an object",
            )
        )
        return {}
    return schemes


def _check_top_level(document: Mapping[str, Any], issues: list[ValidationIssue]) -> None:
    for field in ("openapi", "info", "paths"):
        if field not in document:
            issues.append(
                ValidationIssue(
                    "error", _pointer(field), f"missing required top-level field {field!r}"
                )
            )
    if "openapi" in document:
        version = document["openapi"]
        if not isinstance(version, str) or not version.strip():
            issues.append(
                ValidationIssue(
                    "error", "/openapi", "openapi must be a non-empty version string"
                )
            )
        elif not version.startswith("3.1"):
            issues.append(
                ValidationIssue(
                    "warning",
                    "/openapi",
                    f"expected an OpenAPI 3.1 version, got {version!r}",
                )
            )


def _check_info(document: Mapping[str, Any], issues: list[ValidationIssue]) -> None:
    if "info" not in document:
        return
    info = document["info"]
    if not isinstance(info, Mapping):
        issues.append(ValidationIssue("error", "/info", "info must be an object"))
        return
    for field in ("title", "version"):
        if field not in info:
            issues.append(
                ValidationIssue(
                    "error", f"/info/{field}", f"info.{field} is required"
                )
            )
        elif not isinstance(info[field], str) or not info[field].strip():
            issues.append(
                ValidationIssue(
                    "error", f"/info/{field}", f"info.{field} must be a non-empty string"
                )
            )
    if "description" in info and not isinstance(info["description"], str):
        issues.append(
            ValidationIssue(
                "error", "/info/description", "info.description must be a string"
            )
        )
    if "contact" in info and info["contact"] is not None and not isinstance(info["contact"], Mapping):
        issues.append(
            ValidationIssue("error", "/info/contact", "info.contact must be an object")
        )
    if "license" in info and info["license"] is not None and not isinstance(
        info["license"], (Mapping, str)
    ):
        issues.append(
            ValidationIssue(
                "error", "/info/license", "info.license must be an object or string"
            )
        )


def _check_parameters(
    raw: object,
    pointer: str,
    issues: list[ValidationIssue],
    *,
    inherited: Sequence[tuple[str, str]] = (),
) -> list[tuple[str, str]]:
    if raw is None:
        return []
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence):
        issues.append(
            ValidationIssue("error", pointer, "parameters must be an array")
        )
        return []
    seen: dict[tuple[str, str], int] = {
        key: -1 for key in inherited
    }
    own_keys: list[tuple[str, str]] = []
    for index, parameter in enumerate(raw):
        item_path = f"{pointer}/{index}" if pointer else f"/{index}"
        if not isinstance(parameter, Mapping):
            issues.append(
                ValidationIssue(
                    "error", item_path, "parameter must be an object"
                )
            )
            continue
        name = parameter.get("name")
        location = parameter.get("in")
        if not isinstance(name, str) or not name.strip():
            issues.append(
                ValidationIssue(
                    "error", f"{item_path}/name", "parameter name must be a non-empty string"
                )
            )
            continue
        if not isinstance(location, str) or location not in _PARAMETER_LOCATIONS:
            issues.append(
                ValidationIssue(
                    "error",
                    f"{item_path}/in",
                    "parameter in must be path, query, header, or cookie",
                )
            )
            continue
        key = (name, location)
        if key in seen:
            issues.append(
                ValidationIssue(
                    "error",
                    item_path,
                    f"duplicate parameter {name!r} in {location!r}",
                )
            )
        else:
            seen[key] = index
        own_keys.append(key)
    return own_keys


def _check_responses(
    operation: Mapping[str, Any],
    operation_tokens: tuple[object, ...],
    issues: list[ValidationIssue],
) -> None:
    operation_path = _pointer(*operation_tokens)
    responses_path = f"{operation_path}/responses"
    if "responses" not in operation:
        issues.append(
            ValidationIssue(
                "error", responses_path, "operation must define responses"
            )
        )
        return
    responses = operation["responses"]
    if not isinstance(responses, Mapping):
        issues.append(
            ValidationIssue("error", responses_path, "responses must be an object")
        )
        return
    if not responses:
        issues.append(
            ValidationIssue("error", responses_path, "responses must not be empty")
        )
        return
    for status, response in responses.items():
        status_path = f"{responses_path}/{_escape(status)}"
        if not _valid_status(status):
            issues.append(
                ValidationIssue(
                    "error",
                    status_path,
                    f"invalid response status {status!r}; expected 100-599 or 'default'",
                )
            )
        if not isinstance(response, Mapping):
            issues.append(
                ValidationIssue("error", status_path, "response must be an object")
            )


def _check_security(
    raw: object,
    tokens: tuple[object, ...],
    schemes: Mapping[str, Any],
    issues: list[ValidationIssue],
) -> None:
    if raw is None:
        return
    pointer = _pointer(*tokens)
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence):
        issues.append(
            ValidationIssue("error", pointer, "security must be an array")
        )
        return
    for index, requirement in enumerate(raw):
        requirement_path = f"{pointer}/{index}" if pointer else f"/{index}"
        if not isinstance(requirement, Mapping):
            issues.append(
                ValidationIssue(
                    "error", requirement_path, "security requirement must be an object"
                )
            )
            continue
        for name in requirement:
            if not isinstance(name, str) or not name:
                issues.append(
                    ValidationIssue(
                        "error",
                        requirement_path,
                        "security requirement names must be non-empty strings",
                    )
                )
                continue
            if name not in schemes:
                issues.append(
                    ValidationIssue(
                        "error",
                        f"{requirement_path}/{_escape(name)}",
                        f"security requirement {name!r} is not defined in components.securitySchemes",
                    )
                )


def _check_paths(
    document: Mapping[str, Any],
    schemes: Mapping[str, Any],
    issues: list[ValidationIssue],
) -> None:
    if "paths" not in document:
        return
    paths = document["paths"]
    if not isinstance(paths, Mapping):
        issues.append(ValidationIssue("error", "/paths", "paths must be an object"))
        return
    if not paths:
        issues.append(
            ValidationIssue("error", "/paths", "paths must not be empty")
        )
        return
    operation_ids: dict[str, str] = {}
    for raw_path, path_item in paths.items():
        path = str(raw_path)
        path_tokens: tuple[object, ...] = ("paths", raw_path)
        path_pointer = _pointer(*path_tokens)
        if not isinstance(raw_path, str) or not raw_path.startswith("/"):
            issues.append(
                ValidationIssue(
                    "error", path_pointer, "path keys must start with '/'"
                )
            )
        if not isinstance(path_item, Mapping):
            issues.append(
                ValidationIssue("error", path_pointer, "path item must be an object")
            )
            continue
        path_parameters = _check_parameters(
            path_item.get("parameters"),
            f"{path_pointer}/parameters",
            issues,
        )
        for method in HTTP_METHODS_ORDER:
            if method not in path_item:
                continue
            operation_tokens = path_tokens + (method,)
            operation_pointer = _pointer(*operation_tokens)
            operation = path_item[method]
            if not isinstance(operation, Mapping):
                issues.append(
                    ValidationIssue(
                        "error", operation_pointer, "operation must be an object"
                    )
                )
                continue
            operation_id = operation.get("operationId")
            if isinstance(operation_id, str) and operation_id:
                if operation_id in operation_ids:
                    issues.append(
                        ValidationIssue(
                            "error",
                            f"{operation_pointer}/operationId",
                            f"duplicate operationId {operation_id!r}",
                        )
                    )
                else:
                    operation_ids[operation_id] = operation_pointer
            _check_responses(operation, operation_tokens, issues)
            _check_parameters(
                operation.get("parameters"),
                f"{operation_pointer}/parameters",
                issues,
                inherited=path_parameters,
            )
            _check_security(
                operation.get("security"),
                operation_tokens + ("security",),
                schemes,
                issues,
            )
    _check_security(
        document.get("security"), ("security",), schemes, issues
    )


def _resolve_pointer(document: Mapping[str, Any], reference: str) -> bool:
    if reference == "#":
        return True
    if not reference.startswith("#/"):
        return False
    tokens = [
        token.replace("~1", "/").replace("~0", "~")
        for token in reference[2:].split("/")
    ]
    current: Any = document
    for token in tokens:
        if isinstance(current, Mapping) and token in current:
            current = current[token]
        elif isinstance(current, (list, tuple)) and token.isdigit():
            index = int(token)
            if 0 <= index < len(current):
                current = current[index]
            else:
                return False
        else:
            return False
    return True


def _check_refs(
    value: Any,
    document: Mapping[str, Any],
    issues: list[ValidationIssue],
    tokens: tuple[object, ...],
    active: set[int],
) -> None:
    if isinstance(value, Mapping):
        marker = id(value)
        if marker in active:
            return
        active.add(marker)
        try:
            if "$ref" in value:
                reference = value["$ref"]
                ref_path = _pointer(*tokens, "$ref")
                if not isinstance(reference, str):
                    issues.append(
                        ValidationIssue("error", ref_path, "$ref must be a string")
                    )
                elif reference.startswith("#") and not _resolve_pointer(document, reference):
                    issues.append(
                        ValidationIssue(
                            "error",
                            ref_path,
                            f"$ref target does not exist: {reference}",
                        )
                    )
            for key, child in value.items():
                _check_refs(child, document, issues, tokens + (key,), active)
        finally:
            active.remove(marker)
    elif isinstance(value, (list, tuple)):
        marker = id(value)
        if marker in active:
            return
        active.add(marker)
        try:
            for index, child in enumerate(value):
                _check_refs(child, document, issues, tokens + (index,), active)
        finally:
            active.remove(marker)


def validate_openapi_document(document: object) -> list[ValidationIssue]:
    """Validate structural OpenAPI 3.1 invariants and return sorted issues."""

    if not isinstance(document, Mapping):
        return [ValidationIssue("error", "", "OpenAPI document must be an object")]
    issues: list[ValidationIssue] = []
    _check_top_level(document, issues)
    _check_info(document, issues)
    schemes = _security_schemes(document, issues)
    _check_paths(document, schemes, issues)
    _check_refs(document, document, issues, (), set())
    issues.sort(
        key=lambda issue: (
            _SEVERITY_ORDER[issue.severity],
            issue.path,
            issue.message,
        )
    )
    return issues


def has_errors(issues: Sequence[ValidationIssue]) -> bool:
    """Return whether any issue has error severity."""

    return any(issue.severity == "error" for issue in issues)


__all__ = [
    "DocumentIssue",
    "OpenApiIssue",
    "ValidationIssue",
    "has_errors",
    "validate_openapi_document",
]
