"""Fluent builder for deterministic OpenAPI 3.1 documents."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from http import HTTPStatus
from typing import Any

from .errors import (
    DuplicateOperationIdError,
    DuplicatePathError,
    InvalidOperationError,
    InvalidParameterError,
    InvalidSchemaError,
    InvalidSecuritySchemeError,
    OpenApiValidationError,
)
from .models import (
    HTTP_METHODS,
    HTTP_METHODS_ORDER,
    Info,
    Operation,
    Parameter,
    ParameterLocation,
    RequestBody,
    Response,
    SecurityScheme,
    Server,
    Tag,
    _copy_json,
    parse_path_parameters,
)
from .schema import validate_schema_definition

OPENAPI_VERSION = "3.1.0"
PROBLEM_SCHEMA_NAME = "Problem"
PROBLEM_SCHEMA_REF = "#/components/schemas/Problem"
PROBLEM_MEDIA_TYPE = "application/problem+json"
DEFAULT_ERROR_STATUSES = (400, 401, 403, 404, 500)
_ERROR_DESCRIPTIONS = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    500: "Internal Server Error",
}
_OPENAPI_VERSION_PATTERN = re.compile(r"^3\.1(?:\.\d+)?$")


def _pointer(*tokens: object) -> str:
    if not tokens:
        return ""
    return "/" + "/".join(
        str(token).replace("~", "~0").replace("/", "~1") for token in tokens
    )


def problem_schema() -> dict[str, Any]:
    """Return the RFC 9457 Problem schema component used by error responses."""

    return {
        "type": "object",
        "properties": {
            "type": {"type": "string", "format": "uri"},
            "title": {"type": "string"},
            "status": {"type": "integer", "minimum": 100, "maximum": 599},
            "detail": {"type": "string"},
            "instance": {"type": "string", "format": "uri"},
            "errors": {
                "type": "array",
                "items": {"type": "object", "additionalProperties": True},
            },
        },
        "required": ["title", "status"],
    }


def default_error_responses(
    statuses: Sequence[int | str] | None = None,
    *,
    media_type: str = PROBLEM_MEDIA_TYPE,
    schema_ref: str = PROBLEM_SCHEMA_REF,
) -> dict[str, Response]:
    """Build standard Problem responses for 400/401/403/404/500."""

    selected = DEFAULT_ERROR_STATUSES if statuses is None else statuses
    responses: dict[str, Response] = {}
    for raw_status in selected:
        if isinstance(raw_status, int) and not isinstance(raw_status, bool):
            status_text = str(raw_status)
            description = _ERROR_DESCRIPTIONS.get(
                raw_status,
                HTTPStatus(raw_status).phrase if 100 <= raw_status <= 599 else "Error",
            )
        elif isinstance(raw_status, str):
            status_text = raw_status.strip()
            numeric = int(status_text) if status_text.isdigit() else None
            description = _ERROR_DESCRIPTIONS.get(
                numeric,
                HTTPStatus(numeric).phrase if numeric and 100 <= numeric <= 599 else "Error",
            )
        else:
            raise OpenApiValidationError(
                f"invalid error response status {raw_status!r}", path="/responses"
            )
        response = Response(
            status_text,
            description,
            content={media_type: {"schema": {"$ref": schema_ref}}},
        )
        responses[response.status] = response
    return responses


make_error_responses = default_error_responses


class OpenApiBuilder:
    """Fluent OpenAPI 3.1 document builder."""

    def __init__(
        self,
        title: str | Info = "FlowForge API",
        version: str = "0.9.0",
        *,
        info: Info | None = None,
        description: str | None = None,
        contact: Mapping[str, Any] | None = None,
        license: Mapping[str, Any] | str | None = None,
        servers: Sequence[Server | Mapping[str, Any] | str] | None = None,
        openapi_version: str = OPENAPI_VERSION,
    ) -> None:
        if not isinstance(openapi_version, str) or _OPENAPI_VERSION_PATTERN.fullmatch(openapi_version) is None:
            raise OpenApiValidationError(
                "openapi_version must be a 3.1.x version", path="/openapi"
            )
        if isinstance(title, Info):
            resolved_info = info if info is not None else title
        elif info is not None:
            if not isinstance(info, Info):
                raise TypeError("info must be an Info instance or None")
            resolved_info = info
        else:
            resolved_info = Info(
                title=title,
                version=version,
                description=description,
                contact=contact,
                license=license,
            )
        self.info = resolved_info
        self.openapi_version = openapi_version
        self.servers: list[Server] = []
        self._schemas: dict[str, dict[str, Any]] = {}
        self._security_schemes: dict[str, SecurityScheme] = {}
        self._tags: dict[str, Tag] = {}
        self._operations: list[Operation] = []
        self._operation_ids: dict[str, tuple[str, str]] = {}
        self._path_methods: dict[tuple[str, str], Operation] = {}
        if servers is not None:
            for server in servers:
                self.add_server(server)

    def add_server(
        self,
        server: Server | Mapping[str, Any] | str,
        description: str | None = None,
        variables: Mapping[str, Any] | None = None,
    ) -> OpenApiBuilder:
        if isinstance(server, Server):
            resolved = server
        elif isinstance(server, str):
            resolved = Server(server, description=description, variables=variables)
        elif isinstance(server, Mapping):
            raw = dict(server)
            if description is not None:
                raw["description"] = description
            if variables is not None:
                raw["variables"] = variables
            allowed = {"url", "description", "variables"}
            unknown = sorted(set(raw) - allowed)
            if unknown:
                raise OpenApiValidationError(
                    f"unknown Server field(s): {', '.join(unknown)}", path="/servers"
                )
            resolved = Server(**raw)
        else:
            raise TypeError("server must be a Server, mapping, or URL string")
        self.servers.append(resolved)
        return self

    def add_tag(self, tag: Tag | str, description: str | None = None) -> OpenApiBuilder:
        if isinstance(tag, Tag):
            resolved = tag
        elif isinstance(tag, str):
            resolved = Tag(tag, description=description)
        else:
            raise TypeError("tag must be a Tag or string")
        self._tags[resolved.name] = resolved
        return self

    def add_security_scheme(
        self,
        scheme_name: str | None = None,
        scheme: SecurityScheme | Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> OpenApiBuilder:
        if scheme_name is None and "name" in kwargs and scheme is not None:
            scheme_name = kwargs.pop("name")
        if not isinstance(scheme_name, str) or not scheme_name.strip():
            raise InvalidSecuritySchemeError(
                "security scheme name must be a non-empty string",
                path="/components/securitySchemes",
            )
        if scheme is None:
            if not kwargs:
                raise InvalidSecuritySchemeError(
                    "security scheme definition is required",
                    path=f"/components/securitySchemes/{scheme_name}",
                )
            raw: Mapping[str, Any] = kwargs
        elif isinstance(scheme, Mapping):
            if kwargs:
                raise InvalidSecuritySchemeError(
                    "provide either a scheme mapping or keyword fields, not both",
                    path=f"/components/securitySchemes/{scheme_name}",
                )
            raw = scheme
        elif isinstance(scheme, SecurityScheme):
            if kwargs:
                raise InvalidSecuritySchemeError(
                    "cannot combine SecurityScheme with keyword fields",
                    path=f"/components/securitySchemes/{scheme_name}",
                )
            self._security_schemes[scheme_name] = scheme
            return self
        else:
            raise TypeError("scheme must be a SecurityScheme, mapping, or None")
        data = dict(raw)
        if "in" in data and "in_" not in data:
            data["in_"] = data.pop("in")
        if "bearerFormat" in data and "bearer_format" not in data:
            data["bearer_format"] = data.pop("bearerFormat")
        allowed = {"type", "name", "in_", "scheme", "bearer_format", "flows", "description"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise InvalidSecuritySchemeError(
                f"unknown security scheme field(s): {', '.join(unknown)}",
                path=f"/components/securitySchemes/{scheme_name}",
            )
        resolved = SecurityScheme(**data)
        self._security_schemes[scheme_name] = resolved
        return self

    def add_schema(self, name: str, schema: Mapping[str, Any]) -> OpenApiBuilder:
        if not isinstance(name, str) or not name.strip():
            raise InvalidSchemaError(
                "schema component name must be a non-empty string",
                path="/components/schemas",
            )
        if not isinstance(schema, Mapping):
            raise InvalidSchemaError(
                f"schema component {name!r} must be an object",
                path=_pointer("components", "schemas", name),
            )
        try:
            validate_schema_definition(schema, resolve_refs=False)
        except InvalidSchemaError as exc:
            raise InvalidSchemaError(
                exc.message,
                path=_pointer("components", "schemas", name, exc.path.lstrip("$").lstrip("/")),
                details={"cause_path": exc.path},
            ) from exc
        self._schemas[name] = _copy_json(
            dict(schema), path=_pointer("components", "schemas", name)
        )
        return self

    def _validate_embedded_schema(self, schema: Mapping[str, Any], path: str) -> None:
        try:
            validate_schema_definition(schema, resolve_refs=False)
        except InvalidSchemaError as exc:
            raise InvalidSchemaError(exc.message, path=path) from exc

    def _validate_operation(self, operation: Operation) -> None:
        for index, parameter in enumerate(operation.parameters):
            self._validate_embedded_schema(
                parameter.schema or {},
                _pointer("paths", operation.path, operation.method, "parameters", index, "schema"),
            )
        if operation.request_body is not None:
            for media_type, media in operation.request_body.content.items():
                if isinstance(media, Mapping) and isinstance(media.get("schema"), Mapping):
                    self._validate_embedded_schema(
                        media["schema"],
                        _pointer(
                            "paths", operation.path, operation.method,
                            "requestBody", "content", media_type, "schema",
                        ),
                    )
        for status, response in operation.responses.items():
            if response.content is not None:
                for media_type, media in response.content.items():
                    if isinstance(media, Mapping) and isinstance(media.get("schema"), Mapping):
                        self._validate_embedded_schema(
                            media["schema"],
                            _pointer(
                                "paths", operation.path, operation.method,
                                "responses", status, "content", media_type, "schema",
                            ),
                        )
            if response.headers is not None:
                for header_name, header in response.headers.items():
                    if isinstance(header, Mapping) and isinstance(header.get("schema"), Mapping):
                        self._validate_embedded_schema(
                            header["schema"],
                            _pointer(
                                "paths", operation.path, operation.method,
                                "responses", status, "headers", header_name, "schema",
                            ),
                        )

    def add_operation(
        self,
        operation: Operation | Mapping[str, Any] | str | None = None,
        path: str | None = None,
        *,
        method: str | None = None,
        operation_id: str | None = None,
        summary: str | None = None,
        description: str | None = None,
        tags: Sequence[str] | str | None = None,
        parameters: Sequence[Parameter | Mapping[str, Any]] | None = None,
        request_body: RequestBody | Mapping[str, Any] | None = None,
        responses: Mapping[str | int, Response | Mapping[str, Any]] | None = None,
        security: object = None,
    ) -> OpenApiBuilder:
        if isinstance(operation, str):
            if (
                operation.startswith("/")
                and isinstance(path, str)
                and path.strip().lower() in HTTP_METHODS
            ):
                operation, path = path, operation
            if method is not None:
                raise InvalidOperationError(
                    "HTTP method was supplied more than once", path="/method"
                )
            method = operation
            operation = None
        base: Operation | None
        if isinstance(operation, Operation):
            base = operation
        elif isinstance(operation, Mapping):
            base = Operation.from_dict(operation, method=method, path=path)
        elif operation is None:
            base = None
        else:
            raise TypeError("operation must be an Operation, mapping, method string, or None")
        if base is not None:
            if any(
                value is not None
                for value in (
                    method, path, operation_id, summary, description, tags,
                    parameters, request_body, responses, security,
                )
            ):
                resolved = Operation(
                    method=method if method is not None else base.method,
                    path=path if path is not None else base.path,
                    operation_id=operation_id if operation_id is not None else base.operation_id,
                    summary=summary if summary is not None else base.summary,
                    description=description if description is not None else base.description,
                    tags=tags if tags is not None else base.tags,
                    parameters=parameters if parameters is not None else base.parameters,
                    request_body=request_body if request_body is not None else base.request_body,
                    responses=responses if responses is not None else base.responses,
                    security=security if security is not None else base.security,
                )
            else:
                resolved = base
        else:
            resolved = Operation(
                method=method,  # type: ignore[arg-type]
                path=path,  # type: ignore[arg-type]
                operation_id=operation_id,
                summary=summary,
                description=description,
                tags=tags if tags is not None else (),
                parameters=parameters if parameters is not None else (),
                request_body=request_body,
                responses=responses if responses is not None else {},
                security=security,
            )
        self._validate_embedded_schema_operation(resolved)
        placeholders = parse_path_parameters(resolved.path)
        placeholder_set = set(placeholders)
        declared_path_names: list[str] = []
        seen_parameters: set[tuple[str, str]] = set()
        for index, parameter in enumerate(resolved.parameters):
            key = (parameter.name, parameter.location.value)
            if key in seen_parameters:
                raise InvalidParameterError(
                    f"duplicate parameter {parameter.name!r} in {parameter.location.value!r}",
                    path=_pointer("paths", resolved.path, resolved.method, "parameters", index),
                )
            seen_parameters.add(key)
            if parameter.location is ParameterLocation.PATH:
                declared_path_names.append(parameter.name)
        declared_set = set(declared_path_names)
        for name in placeholders:
            if name not in declared_set:
                raise InvalidParameterError(
                    f"path parameter {name!r} in {resolved.path!r} must be declared",
                    path=_pointer("paths", resolved.path, resolved.method, "parameters"),
                    details={"parameter": name, "path": resolved.path},
                )
        for name in declared_path_names:
            if name not in placeholder_set:
                raise InvalidParameterError(
                    f"declared path parameter {name!r} does not appear in path template {resolved.path!r}",
                    path=_pointer("paths", resolved.path, resolved.method, "parameters"),
                    details={"parameter": name, "path": resolved.path},
                )
        if resolved.operation_id is not None and resolved.operation_id in self._operation_ids:
            existing_path, existing_method = self._operation_ids[resolved.operation_id]
            raise DuplicateOperationIdError(
                resolved.operation_id,
                path=resolved.path,
                method=resolved.method,
                existing_method=existing_method,
                details={"existing_path": existing_path},
            )
        method_key = (resolved.path, resolved.method)
        if method_key in self._path_methods:
            raise DuplicatePathError(
                resolved.path,
                resolved.method,
                operation_id=resolved.operation_id,
            )
        self._operations.append(resolved)
        if resolved.operation_id is not None:
            self._operation_ids[resolved.operation_id] = (resolved.path, resolved.method)
        self._path_methods[method_key] = resolved
        return self

    def _validate_embedded_schema_operation(self, operation: Operation) -> None:
        self._validate_operation(operation)

    def ensure_problem_schema(self) -> OpenApiBuilder:
        if PROBLEM_SCHEMA_NAME not in self._schemas:
            self._schemas[PROBLEM_SCHEMA_NAME] = problem_schema()
        return self

    add_problem_schema = ensure_problem_schema

    def default_error_responses(
        self,
        statuses: Sequence[int | str] | None = None,
        *,
        media_type: str = PROBLEM_MEDIA_TYPE,
        include_problem_schema: bool = True,
    ) -> dict[str, Response]:
        if include_problem_schema:
            self.ensure_problem_schema()
        return default_error_responses(
            statuses, media_type=media_type, schema_ref=PROBLEM_SCHEMA_REF
        )

    def build(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "openapi": self.openapi_version,
            "info": self.info.to_dict(),
        }
        if self.servers:
            document["servers"] = [server.to_dict() for server in self.servers]
        if self._tags:
            document["tags"] = [self._tags[name].to_dict() for name in self._tags]
        grouped: dict[str, dict[str, Operation]] = {}
        for operation in self._operations:
            grouped.setdefault(operation.path, {})[operation.method] = operation
        paths: dict[str, Any] = {}
        for path in sorted(grouped):
            methods = grouped[path]
            paths[path] = {
                method: methods[method].to_dict()
                for method in HTTP_METHODS_ORDER
                if method in methods
            }
        document["paths"] = paths
        components: dict[str, Any] = {}
        if self._schemas:
            components["schemas"] = {
                name: _copy_json(self._schemas[name])
                for name in sorted(self._schemas)
            }
        if self._security_schemes:
            components["securitySchemes"] = {
                name: self._security_schemes[name].to_dict()
                for name in sorted(self._security_schemes)
            }
        if components:
            document["components"] = components
        return document

    def dumps(self, *, indent: int | None = None) -> str:
        return dumps(self.build(), indent=indent)

    to_json = dumps


def dumps(
    document: Mapping[str, Any] | OpenApiBuilder,
    *,
    indent: int | None = None,
) -> str:
    """Serialize an OpenAPI document with deterministic sorted keys."""

    payload = document.build() if isinstance(document, OpenApiBuilder) else document
    if not isinstance(payload, Mapping):
        raise TypeError("document must be a mapping or OpenApiBuilder")
    separators = (",", ":") if indent is None else None
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        indent=indent,
        separators=separators,
        allow_nan=False,
    )


json_dumps = dumps
dumps_document = dumps


__all__ = [
    "DEFAULT_ERROR_STATUSES",
    "OPENAPI_VERSION",
    "PROBLEM_MEDIA_TYPE",
    "PROBLEM_SCHEMA_NAME",
    "PROBLEM_SCHEMA_REF",
    "OpenApiBuilder",
    "default_error_responses",
    "dumps",
    "dumps_document",
    "json_dumps",
    "make_error_responses",
    "problem_schema",
]
