"""Immutable models for OpenAPI 3.1 documents."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ._model_helpers import (
    HTTP_METHODS,
    HTTP_METHODS_ORDER,
    ParameterIn,
    ParameterLocation,
    _copy_json,
    _normalize_security,
    _normalize_status,
    _optional_string,
    _require_string,
    parse_path_parameters,
)
from ._models_io import Info, Parameter, RequestBody, Response, Server
from .errors import (
    InvalidOperationError,
    InvalidParameterError,
    InvalidSecuritySchemeError,
)


@dataclass(frozen=True, slots=True)
class Operation:
    """OpenAPI Operation object bound to one HTTP method and path."""

    method: str
    path: str
    operation_id: str | None = None
    summary: str | None = None
    tags: tuple[str, ...] = ()
    parameters: tuple[Parameter, ...] = ()
    request_body: RequestBody | None = None
    responses: Mapping[str, Response] = field(default_factory=dict)
    security: tuple[dict[str, tuple[str, ...]], ...] | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.method, str):
            raise InvalidOperationError("operation method must be a string", path="/method")
        method = self.method.strip().lower()
        if method not in HTTP_METHODS:
            raise InvalidOperationError(
                f"unsupported HTTP method {self.method!r}", path="/method"
            )
        parse_path_parameters(self.path)
        operation_id = self.operation_id
        if operation_id is not None:
            operation_id = _require_string(
                operation_id,
                field_name="operation_id",
                model="Operation",
                error_type=InvalidOperationError,
                path="/operationId",
            )
        summary = _optional_string(
            self.summary,
            field_name="summary",
            model="Operation",
            path="/summary",
        )
        description = _optional_string(
            self.description,
            field_name="description",
            model="Operation",
            path="/description",
        )
        if isinstance(self.tags, str):
            raw_tags: Sequence[object] = (self.tags,)
        else:
            raw_tags = self.tags
        if not isinstance(raw_tags, Sequence) or isinstance(raw_tags, (bytes, bytearray)):
            raise InvalidOperationError("tags must be an array of strings", path="/tags")
        tags: list[str] = []
        for index, tag in enumerate(raw_tags):
            tags.append(
                _require_string(
                    tag,
                    field_name=f"tags[{index}]",
                    model="Operation",
                    error_type=InvalidOperationError,
                    path=f"/tags/{index}",
                )
            )
        if isinstance(self.parameters, (str, bytes, bytearray)) or not isinstance(
            self.parameters, Sequence
        ):
            raise InvalidOperationError("parameters must be an array", path="/parameters")
        parameters: list[Parameter] = []
        for index, raw_parameter in enumerate(self.parameters):
            if isinstance(raw_parameter, Parameter):
                parameter = raw_parameter
            elif isinstance(raw_parameter, Mapping):
                parameter = Parameter.from_dict(raw_parameter)
            else:
                raise InvalidParameterError(
                    "parameter must be a Parameter or object",
                    path=f"/parameters/{index}",
                )
            parameters.append(parameter)
        if self.request_body is None:
            request_body: RequestBody | None = None
        elif isinstance(self.request_body, RequestBody):
            request_body = self.request_body
        elif isinstance(self.request_body, Mapping):
            request_body = RequestBody.from_dict(self.request_body)
        else:
            raise InvalidOperationError(
                "request_body must be a RequestBody or object", path="/requestBody"
            )
        if not isinstance(self.responses, Mapping):
            raise InvalidOperationError("responses must be an object", path="/responses")
        responses: dict[str, Response] = {}
        for raw_status, raw_response in self.responses.items():
            status = _normalize_status(raw_status, path="/responses/status")
            if isinstance(raw_response, Response):
                response = raw_response
            elif isinstance(raw_response, Mapping):
                response = Response.from_dict(raw_response, status=status)
            else:
                raise InvalidOperationError(
                    "response must be a Response or object",
                    path=f"/responses/{status}",
                )
            responses[status] = response
        security = _normalize_security(self.security, path="/security")
        object.__setattr__(self, "method", method)
        object.__setattr__(self, "operation_id", operation_id)
        object.__setattr__(self, "summary", summary)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "tags", tuple(tags))
        object.__setattr__(self, "parameters", tuple(parameters))
        object.__setattr__(self, "request_body", request_body)
        object.__setattr__(self, "responses", responses)
        object.__setattr__(self, "security", security)

    @property
    def upper_method(self) -> str:
        return self.method.upper()

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if self.summary is not None:
            result["summary"] = self.summary
        if self.description is not None:
            result["description"] = self.description
        if self.operation_id is not None:
            result["operationId"] = self.operation_id
        if self.tags:
            result["tags"] = list(self.tags)
        if self.parameters:
            result["parameters"] = [parameter.to_dict() for parameter in self.parameters]
        if self.request_body is not None:
            result["requestBody"] = self.request_body.to_dict()
        result["responses"] = {
            status: self.responses[status].to_openapi()
            for status in sorted(
                self.responses,
                key=lambda item: (item == "default", int(item) if item.isdigit() else 0, item),
            )
        }
        if self.security is not None:
            result["security"] = [
                {name: list(scopes) for name, scopes in requirement.items()}
                for requirement in self.security
            ]
        return result

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any],
        *,
        method: str | None = None,
        path: str | None = None,
    ) -> Operation:
        if not isinstance(raw, Mapping):
            raise InvalidOperationError("operation must be an object", path="/operation")
        resolved_method = method if method is not None else raw.get("method")
        resolved_path = path if path is not None else raw.get("path")
        return cls(
            method=resolved_method,  # type: ignore[arg-type]
            path=resolved_path,  # type: ignore[arg-type]
            operation_id=raw.get("operationId", raw.get("operation_id")),
            summary=raw.get("summary"),
            tags=raw.get("tags", ()),
            parameters=raw.get("parameters", ()),
            request_body=raw.get("requestBody", raw.get("request_body")),
            responses=raw.get("responses", {}),
            security=raw.get("security"),
            description=raw.get("description"),
        )


@dataclass(frozen=True, slots=True)
class PathItem:
    """OpenAPI PathItem object grouping operations for one path."""

    path: str
    operations: Mapping[str, Operation] | Sequence[Operation] = field(default_factory=dict)
    parameters: tuple[Parameter, ...] = ()
    summary: str | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        parse_path_parameters(self.path)
        raw_operations: list[tuple[str, Operation]] = []
        if isinstance(self.operations, Mapping):
            for raw_method, raw_operation in self.operations.items():
                if not isinstance(raw_method, str):
                    raise InvalidOperationError("method keys must be strings", path="/pathItem")
                if isinstance(raw_operation, Operation):
                    operation = raw_operation
                elif isinstance(raw_operation, Mapping):
                    operation = Operation.from_dict(
                        raw_operation, method=raw_method, path=self.path
                    )
                else:
                    raise InvalidOperationError(
                        "path item operations must be Operation objects",
                        path=f"/{raw_method}",
                    )
                raw_operations.append((raw_method.strip().lower(), operation))
        elif isinstance(self.operations, Sequence) and not isinstance(
            self.operations, (str, bytes, bytearray)
        ):
            for operation in self.operations:
                if not isinstance(operation, Operation):
                    raise InvalidOperationError(
                        "path item operations must be Operation objects", path="/pathItem"
                    )
                raw_operations.append((operation.method, operation))
        else:
            raise InvalidOperationError("operations must be an object or array", path="/pathItem")
        normalized: dict[str, Operation] = {}
        for method, operation in raw_operations:
            if method not in HTTP_METHODS:
                raise InvalidOperationError(
                    f"unsupported HTTP method {method!r}", path="/pathItem"
                )
            if method in normalized:
                raise InvalidOperationError(
                    f"duplicate operation for method {method.upper()}", path="/pathItem"
                )
            normalized[method] = operation
        ordered = {
            method: normalized[method]
            for method in HTTP_METHODS_ORDER
            if method in normalized
        }
        parameters: list[Parameter] = []
        for index, raw_parameter in enumerate(self.parameters):
            if isinstance(raw_parameter, Parameter):
                parameters.append(raw_parameter)
            elif isinstance(raw_parameter, Mapping):
                parameters.append(Parameter.from_dict(raw_parameter))
            else:
                raise InvalidParameterError(
                    "path-level parameter must be a Parameter or object",
                    path=f"/parameters/{index}",
                )
        object.__setattr__(self, "operations", ordered)
        object.__setattr__(self, "parameters", tuple(parameters))
        object.__setattr__(
            self,
            "summary",
            _optional_string(self.summary, field_name="summary", model="PathItem"),
        )
        object.__setattr__(
            self,
            "description",
            _optional_string(self.description, field_name="description", model="PathItem"),
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if self.summary is not None:
            result["summary"] = self.summary
        if self.description is not None:
            result["description"] = self.description
        for method in HTTP_METHODS_ORDER:
            if method in self.operations:
                result[method] = self.operations[method].to_dict()
        if self.parameters:
            result["parameters"] = [parameter.to_dict() for parameter in self.parameters]
        return result


@dataclass(frozen=True, slots=True)
class SecurityScheme:
    """Simplified OpenAPI SecurityScheme for apiKey, http bearer/basic, and oauth2."""

    type: str
    name: str | None = None
    in_: str | None = None
    scheme: str | None = None
    bearer_format: str | None = None
    flows: Mapping[str, Any] | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.type, str) or not self.type.strip():
            raise InvalidSecuritySchemeError(
                "security scheme type must be a non-empty string",
                path="/components/securitySchemes/type",
            )
        raw_type = self.type.strip()
        lowered = raw_type.lower()
        scheme = self.scheme
        name = self.name
        in_ = self.in_
        if lowered in {"bearer", "basic"}:
            scheme = lowered
            scheme_type = "http"
        elif lowered in {"apikey", "api_key", "api-key"}:
            scheme_type = "apiKey"
        elif lowered == "http":
            scheme_type = "http"
            if scheme is None and isinstance(name, str) and in_ is None:
                scheme = name
                name = None
        elif lowered == "oauth2":
            scheme_type = "oauth2"
        else:
            raise InvalidSecuritySchemeError(
                f"unsupported security scheme type {self.type!r}",
                path="/components/securitySchemes/type",
            )
        description = _optional_string(
            self.description,
            field_name="description",
            model="SecurityScheme",
            path="/components/securitySchemes/description",
        )
        if scheme_type == "apiKey":
            name = _require_string(
                name,
                field_name="name",
                model="SecurityScheme",
                error_type=InvalidSecuritySchemeError,
                path="/components/securitySchemes/name",
            )
            if in_ not in {"header", "query", "cookie"}:
                raise InvalidSecuritySchemeError(
                    "apiKey security scheme 'in' must be header, query, or cookie",
                    path="/components/securitySchemes/in",
                )
            object.__setattr__(self, "name", name)
            object.__setattr__(self, "in_", in_)
            object.__setattr__(self, "scheme", None)
            object.__setattr__(self, "flows", None)
            object.__setattr__(self, "bearer_format", None)
        elif scheme_type == "http":
            if not isinstance(scheme, str) or scheme.strip().lower() not in {"bearer", "basic"}:
                raise InvalidSecuritySchemeError(
                    "http security scheme must be 'bearer' or 'basic'",
                    path="/components/securitySchemes/scheme",
                )
            scheme = scheme.strip().lower()
            bearer_format = _optional_string(
                self.bearer_format,
                field_name="bearer_format",
                model="SecurityScheme",
                path="/components/securitySchemes/bearerFormat",
            )
            if scheme == "basic" and bearer_format is not None:
                raise InvalidSecuritySchemeError(
                    "bearer_format is only valid for bearer schemes",
                    path="/components/securitySchemes/bearerFormat",
                )
            object.__setattr__(self, "name", None)
            object.__setattr__(self, "in_", None)
            object.__setattr__(self, "scheme", scheme)
            object.__setattr__(self, "bearer_format", bearer_format)
            object.__setattr__(self, "flows", None)
        else:
            if not isinstance(self.flows, Mapping) or not self.flows:
                raise InvalidSecuritySchemeError(
                    "oauth2 security scheme requires a non-empty flows object",
                    path="/components/securitySchemes/flows",
                )
            flows = _copy_json(
                dict(self.flows),
                path="/components/securitySchemes/flows",
                error_type=InvalidSecuritySchemeError,
            )
            for flow_name, flow in flows.items():
                if not isinstance(flow, Mapping):
                    raise InvalidSecuritySchemeError(
                        f"oauth2 flow {flow_name!r} must be an object",
                        path=f"/components/securitySchemes/flows/{flow_name}",
                    )
            object.__setattr__(self, "name", None)
            object.__setattr__(self, "in_", None)
            object.__setattr__(self, "scheme", None)
            object.__setattr__(self, "bearer_format", None)
            object.__setattr__(self, "flows", flows)
        object.__setattr__(self, "type", scheme_type)
        object.__setattr__(self, "description", description)

    @classmethod
    def api_key(
        cls,
        name: str,
        *,
        location: str = "header",
        description: str | None = None,
    ) -> SecurityScheme:
        return cls(type="apiKey", name=name, in_=location, description=description)

    @classmethod
    def http(
        cls,
        scheme: str = "bearer",
        *,
        bearer_format: str | None = None,
        description: str | None = None,
    ) -> SecurityScheme:
        return cls(
            type="http",
            scheme=scheme,
            bearer_format=bearer_format,
            description=description,
        )

    @classmethod
    def bearer(
        cls,
        *,
        bearer_format: str | None = None,
        description: str | None = None,
    ) -> SecurityScheme:
        return cls.http("bearer", bearer_format=bearer_format, description=description)

    @classmethod
    def basic(cls, *, description: str | None = None) -> SecurityScheme:
        return cls.http("basic", description=description)

    @classmethod
    def oauth2(
        cls,
        flows: Mapping[str, Any],
        *,
        description: str | None = None,
    ) -> SecurityScheme:
        return cls(type="oauth2", flows=flows, description=description)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"type": self.type}
        if self.type == "apiKey":
            result["name"] = self.name
            result["in"] = self.in_
        elif self.type == "http":
            result["scheme"] = self.scheme
            if self.bearer_format is not None:
                result["bearerFormat"] = self.bearer_format
        elif self.type == "oauth2":
            result["flows"] = _copy_json(dict(self.flows or {}))
        if self.description is not None:
            result["description"] = self.description
        return result


@dataclass(frozen=True, slots=True)
class Tag:
    """OpenAPI Tag object."""

    name: str
    description: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "name",
            _require_string(self.name, field_name="name", model="Tag", path="/tags/name"),
        )
        object.__setattr__(
            self,
            "description",
            _optional_string(
                self.description,
                field_name="description",
                model="Tag",
                path="/tags/description",
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"name": self.name}
        if self.description is not None:
            result["description"] = self.description
        return result


__all__ = [
    "HTTP_METHODS",
    "HTTP_METHODS_ORDER",
    "Info",
    "Operation",
    "Parameter",
    "ParameterIn",
    "ParameterLocation",
    "PathItem",
    "RequestBody",
    "Response",
    "SecurityScheme",
    "Server",
    "Tag",
    "parse_path_parameters",
]
