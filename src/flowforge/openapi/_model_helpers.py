"""Private helpers shared by OpenAPI model modules."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from enum import StrEnum
from http import HTTPStatus
from typing import Any

from .errors import InvalidOperationError, OpenApiValidationError

HTTP_METHODS_ORDER = (
    "get",
    "put",
    "post",
    "delete",
    "options",
    "head",
    "patch",
    "trace",
)
HTTP_METHODS = frozenset(HTTP_METHODS_ORDER)


def _copy_json(
    value: Any,
    *,
    path: str = "$",
    error_type: type[OpenApiValidationError] = OpenApiValidationError,
) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise error_type("value must be a finite JSON number", path=path)
        return value
    if isinstance(value, Mapping):
        copied: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise error_type("object keys must be strings", path=path)
            copied[key] = _copy_json(
                nested, path=f"{path}.{key}", error_type=error_type
            )
        return copied
    if isinstance(value, (list, tuple)):
        return [
            _copy_json(item, path=f"{path}[{index}]", error_type=error_type)
            for index, item in enumerate(value)
        ]
    raise error_type(
        f"value of type {type(value).__name__} is not JSON-compatible", path=path
    )


def _require_string(
    value: object,
    *,
    field_name: str,
    model: str,
    error_type: type[OpenApiValidationError] = OpenApiValidationError,
    path: str | None = None,
    non_empty: bool = True,
) -> str:
    resolved_path = path or f"/{model}/{field_name}"
    if not isinstance(value, str):
        raise error_type(f"{model}.{field_name} must be a string", path=resolved_path)
    if non_empty and not value.strip():
        raise error_type(
            f"{model}.{field_name} must not be empty", path=resolved_path
        )
    return value


def _optional_string(
    value: object,
    *,
    field_name: str,
    model: str,
    path: str | None = None,
) -> str | None:
    if value is None:
        return None
    return _require_string(
        value,
        field_name=field_name,
        model=model,
        path=path,
        non_empty=False,
    )


def _require_mapping(
    value: object,
    *,
    field_name: str,
    model: str,
    error_type: type[OpenApiValidationError] = OpenApiValidationError,
    path: str | None = None,
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise error_type(
            f"{model}.{field_name} must be an object",
            path=path or f"/{model}/{field_name}",
        )
    return value


def _normalize_status(
    status: object,
    *,
    path: str = "/responses/status",
) -> str:
    if isinstance(status, bool):
        raise OpenApiValidationError(
            "response status must be 100-599 or 'default'", path=path
        )
    if isinstance(status, int):
        if 100 <= status <= 599:
            return str(status)
        raise OpenApiValidationError(
            f"invalid response status {status!r}; expected 100-599 or 'default'",
            path=path,
        )
    if isinstance(status, str):
        text = status.strip()
        if text.lower() == "default":
            return "default"
        if len(text) == 3 and text.isdigit() and 100 <= int(text) <= 599:
            return text
    raise OpenApiValidationError(
        f"invalid response status {status!r}; expected 100-599 or 'default'",
        path=path,
    )


def _status_description(status: str) -> str:
    if status == "default":
        return "Error"
    try:
        return HTTPStatus(int(status)).phrase
    except ValueError:
        return "Response"


def parse_path_parameters(path: str) -> tuple[str, ...]:
    """Parse and validate ``{name}`` path-template parameters."""

    if not isinstance(path, str) or not path:
        raise InvalidOperationError("path must be a non-empty string", path="/path")
    if not path.startswith("/"):
        raise InvalidOperationError("path must start with '/'", path="/path")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in path):
        raise InvalidOperationError(
            "path must not contain whitespace or control characters", path="/path"
        )
    if "?" in path or "#" in path:
        raise InvalidOperationError(
            "path must not contain a query string or fragment", path="/path"
        )
    names: list[str] = []
    index = 0
    while index < len(path):
        char = path[index]
        if char == "}":
            raise InvalidOperationError("unbalanced '}' in path template", path="/path")
        if char != "{":
            index += 1
            continue
        end = path.find("}", index + 1)
        if end == -1:
            raise InvalidOperationError("unclosed '{' in path template", path="/path")
        name = path[index + 1 : end]
        if not name or "{" in name or "/" in name:
            raise InvalidOperationError("invalid path parameter placeholder", path="/path")
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in name):
            raise InvalidOperationError(
                "path parameter names must not contain whitespace or control characters",
                path="/path",
            )
        if name in names:
            raise InvalidOperationError(
                f"duplicate path parameter placeholder {name!r}", path="/path"
            )
        names.append(name)
        index = end + 1
    return tuple(names)


class ParameterLocation(StrEnum):
    """Allowed OpenAPI parameter locations."""

    PATH = "path"
    QUERY = "query"
    HEADER = "header"
    COOKIE = "cookie"


ParameterIn = ParameterLocation


def _normalize_content(
    content: object,
    *,
    path: str,
    error_type: type[OpenApiValidationError] = OpenApiValidationError,
) -> dict[str, Any]:
    if not isinstance(content, Mapping):
        raise error_type("content must be an object", path=path)
    normalized: dict[str, Any] = {}
    for media_type, value in content.items():
        if not isinstance(media_type, str) or not media_type.strip():
            raise error_type("media type keys must be non-empty strings", path=path)
        if not isinstance(value, Mapping):
            raise error_type(
                f"content for {media_type!r} must be an object",
                path=f"{path}.{media_type}",
            )
        copied = _copy_json(
            dict(value), path=f"{path}.{media_type}", error_type=error_type
        )
        if any(key in copied for key in ("schema", "example", "examples", "encoding")):
            normalized[media_type] = copied
        else:
            normalized[media_type] = {"schema": copied}
    return {key: normalized[key] for key in sorted(normalized)}


def _normalize_security(
    security: object,
    *,
    path: str = "/security",
) -> tuple[dict[str, tuple[str, ...]], ...] | None:
    if security is None:
        return None
    if isinstance(security, Mapping):
        raw_requirements: list[object] = [security]
    elif isinstance(security, Sequence) and not isinstance(security, (str, bytes, bytearray)):
        raw_requirements = list(security)
    else:
        raise InvalidOperationError("security must be an array of objects", path=path)
    normalized: list[dict[str, tuple[str, ...]]] = []
    for index, requirement in enumerate(raw_requirements):
        if not isinstance(requirement, Mapping):
            raise InvalidOperationError(
                "each security requirement must be an object",
                path=f"{path}[{index}]",
            )
        entry: dict[str, tuple[str, ...]] = {}
        for name, scopes in requirement.items():
            if not isinstance(name, str) or not name.strip():
                raise InvalidOperationError(
                    "security scheme names must be non-empty strings", path=path
                )
            if scopes is None:
                scope_tuple: tuple[str, ...] = ()
            elif isinstance(scopes, Sequence) and not isinstance(scopes, (str, bytes, bytearray)):
                scope_values = list(scopes)
                if any(not isinstance(scope, str) for scope in scope_values):
                    raise InvalidOperationError(
                        "security scopes must be strings", path=f"{path}[{index}]"
                    )
                scope_tuple = tuple(scope_values)
            else:
                raise InvalidOperationError(
                    "security scopes must be an array of strings",
                    path=f"{path}[{index}]",
                )
            entry[name] = scope_tuple
        normalized.append(entry)
    return tuple(normalized)


__all__ = [
    "HTTP_METHODS",
    "HTTP_METHODS_ORDER",
    "ParameterIn",
    "ParameterLocation",
    "_copy_json",
    "_normalize_content",
    "_normalize_security",
    "_normalize_status",
    "_optional_string",
    "_require_mapping",
    "_require_string",
    "_status_description",
    "parse_path_parameters",
]
