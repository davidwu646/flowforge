"""OpenAPI input/output model objects."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ._model_helpers import (
    ParameterLocation,
    _copy_json,
    _normalize_content,
    _normalize_status,
    _optional_string,
    _require_mapping,
    _require_string,
    _status_description,
)
from .errors import InvalidParameterError, OpenApiValidationError


@dataclass(frozen=True, slots=True)
class Info:
    """OpenAPI Info object."""

    title: str
    version: str
    description: str | None = None
    contact: Mapping[str, Any] | None = None
    license: Mapping[str, Any] | str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "title",
            _require_string(self.title, field_name="title", model="Info", path="/info/title"),
        )
        object.__setattr__(
            self,
            "version",
            _require_string(
                self.version, field_name="version", model="Info", path="/info/version"
            ),
        )
        object.__setattr__(
            self,
            "description",
            _optional_string(
                self.description,
                field_name="description",
                model="Info",
                path="/info/description",
            ),
        )
        if self.contact is not None:
            contact = _require_mapping(
                self.contact,
                field_name="contact",
                model="Info",
                path="/info/contact",
            )
            object.__setattr__(
                self,
                "contact",
                _copy_json(dict(contact), path="/info/contact"),
            )
        if self.license is not None:
            if isinstance(self.license, str):
                license_obj: dict[str, Any] = {
                    "name": _require_string(
                        self.license,
                        field_name="license",
                        model="Info",
                        path="/info/license",
                    )
                }
            else:
                license_raw = _require_mapping(
                    self.license,
                    field_name="license",
                    model="Info",
                    path="/info/license",
                )
                license_obj = _copy_json(dict(license_raw), path="/info/license")
                _require_string(
                    license_obj.get("name"),
                    field_name="license.name",
                    model="Info",
                    path="/info/license/name",
                )
            object.__setattr__(self, "license", license_obj)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"title": self.title, "version": self.version}
        if self.description is not None:
            result["description"] = self.description
        if self.contact is not None:
            result["contact"] = _copy_json(dict(self.contact))
        if self.license is not None:
            result["license"] = _copy_json(dict(self.license))
        return result


@dataclass(frozen=True, slots=True)
class Server:
    """OpenAPI Server object."""

    url: str
    description: str | None = None
    variables: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        url = _require_string(
            self.url, field_name="url", model="Server", path="/servers/url"
        )
        if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
            raise OpenApiValidationError(
                "Server.url must not contain whitespace or control characters",
                path="/servers/url",
            )
        object.__setattr__(self, "url", url)
        object.__setattr__(
            self,
            "description",
            _optional_string(
                self.description,
                field_name="description",
                model="Server",
                path="/servers/description",
            ),
        )
        if self.variables is not None:
            variables = _require_mapping(
                self.variables,
                field_name="variables",
                model="Server",
                path="/servers/variables",
            )
            object.__setattr__(
                self,
                "variables",
                _copy_json(dict(variables), path="/servers/variables"),
            )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"url": self.url}
        if self.description is not None:
            result["description"] = self.description
        if self.variables is not None:
            result["variables"] = _copy_json(dict(self.variables))
        return result


@dataclass(frozen=True, slots=True)
class Parameter:
    """OpenAPI Parameter object."""

    name: str
    location: ParameterLocation | str
    required: bool | None = None
    schema: Mapping[str, Any] | None = None
    description: str | None = None
    example: Any = None

    def __post_init__(self) -> None:
        name = _require_string(
            self.name,
            field_name="name",
            model="Parameter",
            error_type=InvalidParameterError,
            path="/parameters/name",
        )
        if any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise InvalidParameterError(
                "Parameter.name must not contain control characters",
                path="/parameters/name",
            )
        if isinstance(self.location, ParameterLocation):
            location = self.location
        else:
            try:
                location = ParameterLocation(self.location)
            except (TypeError, ValueError) as exc:
                raise InvalidParameterError(
                    f"invalid parameter location {self.location!r}",
                    path="/parameters/in",
                ) from exc
        if self.required is None:
            required = location is ParameterLocation.PATH
        elif isinstance(self.required, bool):
            required = self.required
        else:
            raise InvalidParameterError(
                "Parameter.required must be a boolean",
                path="/parameters/required",
            )
        if location is ParameterLocation.PATH and not required:
            raise InvalidParameterError(
                "path parameters must be required",
                path="/parameters/required",
                details={"name": name, "location": location.value},
            )
        if self.schema is None:
            schema_raw: Mapping[str, Any] = {"type": "string"}
        else:
            schema_raw = _require_mapping(
                self.schema,
                field_name="schema",
                model="Parameter",
                error_type=InvalidParameterError,
                path="/parameters/schema",
            )
        schema = _copy_json(
            dict(schema_raw),
            path="/parameters/schema",
            error_type=InvalidParameterError,
        )
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "location", location)
        object.__setattr__(self, "required", required)
        object.__setattr__(self, "schema", schema)
        object.__setattr__(
            self,
            "description",
            _optional_string(
                self.description,
                field_name="description",
                model="Parameter",
                path="/parameters/description",
            ),
        )
        if self.example is not None:
            object.__setattr__(
                self,
                "example",
                _copy_json(
                    self.example,
                    path="/parameters/example",
                    error_type=InvalidParameterError,
                ),
            )

    @property
    def in_(self) -> str:
        return self.location.value

    def header_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"schema": _copy_json(dict(self.schema or {}))}
        if self.required:
            result["required"] = True
        if self.description is not None:
            result["description"] = self.description
        if self.example is not None:
            result["example"] = _copy_json(self.example)
        return result

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "name": self.name,
            "in": self.location.value,
            "required": self.required,
            "schema": _copy_json(dict(self.schema or {})),
        }
        if self.description is not None:
            result["description"] = self.description
        if self.example is not None:
            result["example"] = _copy_json(self.example)
        return result

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Parameter:
        if not isinstance(raw, Mapping):
            raise InvalidParameterError("parameter must be an object", path="/parameters")
        location = raw.get("in", raw.get("location"))
        if "name" not in raw:
            raise InvalidParameterError("parameter name is required", path="/parameters/name")
        if location is None:
            raise InvalidParameterError("parameter location is required", path="/parameters/in")
        return cls(
            name=raw["name"],
            location=location,
            required=raw.get("required"),
            schema=raw.get("schema"),
            description=raw.get("description"),
            example=raw.get("example"),
        )


@dataclass(frozen=True, slots=True)
class RequestBody:
    """OpenAPI RequestBody object."""

    content: Mapping[str, Any] = field(default_factory=dict)
    description: str | None = None
    required: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "content",
            _normalize_content(
                {} if self.content is None else self.content,
                path="/requestBody/content",
            ),
        )
        object.__setattr__(
            self,
            "description",
            _optional_string(
                self.description,
                field_name="description",
                model="RequestBody",
                path="/requestBody/description",
            ),
        )
        if not isinstance(self.required, bool):
            raise OpenApiValidationError(
                "RequestBody.required must be a boolean", path="/requestBody/required"
            )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"content": _copy_json(dict(self.content))}
        if self.description is not None:
            result["description"] = self.description
        result["required"] = self.required
        return result

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RequestBody:
        if not isinstance(raw, Mapping):
            raise OpenApiValidationError(
                "requestBody must be an object", path="/requestBody"
            )
        return cls(
            content=raw.get("content", {}),
            description=raw.get("description"),
            required=raw.get("required", False),
        )


def _normalize_headers(headers: object, *, path: str) -> dict[str, Any]:
    if not isinstance(headers, Mapping):
        raise OpenApiValidationError("response headers must be an object", path=path)
    normalized: dict[str, Any] = {}
    for name, value in headers.items():
        if not isinstance(name, str) or not name.strip():
            raise OpenApiValidationError(
                "header names must be non-empty strings", path=path
            )
        if isinstance(value, Parameter):
            normalized[name] = value.header_dict()
        elif isinstance(value, Mapping):
            normalized[name] = _copy_json(dict(value), path=f"{path}.{name}")
        else:
            raise OpenApiValidationError(
                f"header {name!r} must be an object or Parameter", path=f"{path}.{name}"
            )
    return {key: normalized[key] for key in sorted(normalized)}


@dataclass(frozen=True, slots=True)
class Response:
    """OpenAPI Response object with a status key used by the builder."""

    status: str | int
    description: str | None = None
    content: Mapping[str, Any] | None = None
    headers: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        status = _normalize_status(self.status)
        description = (
            _status_description(status)
            if self.description is None
            else _require_string(
                self.description,
                field_name="description",
                model="Response",
                path=f"/responses/{status}/description",
                non_empty=False,
            )
        )
        content = None
        if self.content is not None:
            content = _normalize_content(
                self.content, path=f"/responses/{status}/content"
            )
        headers = None
        if self.headers is not None:
            headers = _normalize_headers(
                self.headers, path=f"/responses/{status}/headers"
            )
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "content", content)
        object.__setattr__(self, "headers", headers)

    def to_openapi(self) -> dict[str, Any]:
        result: dict[str, Any] = {"description": self.description}
        if self.content is not None:
            result["content"] = _copy_json(dict(self.content))
        if self.headers is not None:
            result["headers"] = _copy_json(dict(self.headers))
        return result

    def to_dict(self) -> dict[str, Any]:
        result = {"status": self.status}
        result.update(self.to_openapi())
        return result

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any],
        *,
        status: str | int | None = None,
    ) -> Response:
        if not isinstance(raw, Mapping):
            raise OpenApiValidationError("response must be an object", path="/responses")
        resolved_status = status if status is not None else raw.get("status")
        if resolved_status is None:
            raise OpenApiValidationError(
                "response status is required", path="/responses/status"
            )
        return cls(
            status=resolved_status,
            description=raw.get("description"),
            content=raw.get("content"),
            headers=raw.get("headers"),
        )


__all__ = ["Info", "Parameter", "RequestBody", "Response", "Server"]
