"""Dependency-free WSGI JSON API for FlowForge."""

from __future__ import annotations

import hmac
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, unquote

from .. import __version__
from ..domain.errors import FlowForgeError
from ..nodes.catalog import node_catalog
from ..persistence.errors import (
    DuplicateRecordError,
    RecordNotFoundError,
    VersionConflictError,
)
from .errors import ApplicationError, ValidationError
from .service import WorkflowService

LOGGER = logging.getLogger(__name__)
DEFAULT_MAX_BODY_BYTES = 1_048_576

StartResponse = Callable[
    [str, list[tuple[str, str]], Any],
    Callable[[bytes], Any],
]


@dataclass(frozen=True, slots=True)
class _Response:
    status_code: int
    body: bytes = b""
    headers: tuple[tuple[str, str], ...] = ()


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _error_payload(
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": {} if details is None else details,
        }
    }


def _error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    headers: tuple[tuple[str, str], ...] = (),
) -> _Response:
    return _Response(
        status_code=status_code,
        body=_json_bytes(_error_payload(code, message, details)),
        headers=headers,
    )


def _application_error_response(error: ApplicationError) -> _Response:
    return _error_response(
        error.status_code,
        error.code,
        error.message,
        details=dict(error.details),
    )


def _exception_response(error: Exception) -> _Response:
    if isinstance(error, ApplicationError):
        return _application_error_response(error)
    if isinstance(error, (VersionConflictError, DuplicateRecordError)):
        return _error_response(409, error.code, error.message, details=dict(error.details))
    if isinstance(error, RecordNotFoundError):
        return _error_response(404, error.code, error.message, details=dict(error.details))
    if isinstance(error, FlowForgeError):
        return _error_response(422, error.code, error.message, details=dict(error.details))
    return _error_response(500, "INTERNAL_ERROR", "Internal server error")


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value}")


class FlowForgeWSGIApp:
    """Thread-safe WSGI callable exposing FlowForge's REST JSON API."""

    def __init__(
        self,
        service: WorkflowService,
        api_key: str | None = None,
        *,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        if service is None:
            raise TypeError("service is required")
        if api_key is not None and not isinstance(api_key, str):
            raise TypeError("api_key must be a string or None")
        if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int):
            raise TypeError("max_body_bytes must be an integer")
        if max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be positive")
        self.service = service
        self.max_body_bytes = max_body_bytes
        self._api_key = api_key if api_key else None

    def __call__(
        self,
        environ: dict[str, Any],
        start_response: StartResponse,
    ) -> Iterable[bytes]:
        try:
            response = self._dispatch(environ)
        except Exception as error:
            if not isinstance(error, ApplicationError):
                LOGGER.exception("Unhandled error while serving FlowForge API")
            response = _exception_response(error)
        return self._send(start_response, response)

    def _dispatch(self, environ: dict[str, Any]) -> _Response:
        method = str(environ.get("REQUEST_METHOD", "GET")).upper()
        raw_path = str(environ.get("PATH_INFO", "/") or "/")
        path = raw_path.rstrip("/") or "/"

        if path == "/health":
            if method != "GET":
                return self._method_not_allowed("GET")
            return self._json_response(
                200,
                {"status": "ok", "service": "flowforge", "version": __version__},
            )

        if not self._is_authorized(environ):
            return _error_response(
                401,
                "UNAUTHORIZED",
                "Missing or invalid API key",
                headers=(("WWW-Authenticate", "Bearer"),),
            )

        parts = [unquote(part) for part in path.split("/") if part]
        if parts == ["api", "v1", "nodes"]:
            if method != "GET":
                return self._method_not_allowed("GET")
            items = [spec.to_dict() for spec in node_catalog()]
            return self._json_response(200, {"items": items, "total": len(items)})

        if parts == ["api", "v1", "workflows"]:
            if method == "GET":
                return self._list_workflows(environ)
            if method == "POST":
                return self._create_workflow(environ)
            return self._method_not_allowed("GET, POST")

        if len(parts) == 4 and parts[:3] == ["api", "v1", "workflows"]:
            workflow_id = parts[3]
            if method == "GET":
                workflow = self.service.get_workflow(workflow_id)
                return self._json_response(200, workflow.to_dict())
            if method == "PUT":
                return self._update_workflow(environ, workflow_id)
            if method == "DELETE":
                self.service.delete_workflow(
                    workflow_id,
                    expected_version=self._if_match_version(environ),
                )
                return _Response(204)
            return self._method_not_allowed("GET, PUT, DELETE")

        if (
            len(parts) == 5
            and parts[:3] == ["api", "v1", "workflows"]
            and parts[4] == "runs"
        ):
            workflow_id = parts[3]
            if method != "POST":
                return self._method_not_allowed("POST")
            return self._trigger_run(environ, workflow_id)

        if parts == ["api", "v1", "runs"]:
            if method != "GET":
                return self._method_not_allowed("GET")
            return self._list_runs(environ)

        if len(parts) == 4 and parts[:3] == ["api", "v1", "runs"]:
            if method != "GET":
                return self._method_not_allowed("GET")
            run = self.service.get_run(parts[3])
            return self._json_response(200, run.to_dict())

        return _error_response(404, "ROUTE_NOT_FOUND", "Route not found")

    def _is_authorized(self, environ: dict[str, Any]) -> bool:
        if self._api_key is None:
            return True
        candidates: list[str] = []
        header_key = environ.get("HTTP_X_API_KEY")
        if isinstance(header_key, str):
            candidates.append(header_key)
        authorization = environ.get("HTTP_AUTHORIZATION")
        if isinstance(authorization, str):
            scheme, separator, credential = authorization.partition(" ")
            if separator and scheme.lower() == "bearer":
                candidates.append(credential.strip())
        expected = self._api_key.encode("utf-8")
        if not candidates:
            hmac.compare_digest(b"", expected)
            return False
        valid = False
        for candidate in candidates:
            if hmac.compare_digest(candidate.encode("utf-8"), expected):
                valid = True
        return valid

    def _create_workflow(self, environ: dict[str, Any]) -> _Response:
        payload = self._read_json_object(environ)
        workflow = self.service.create_workflow(payload)
        return self._json_response(201, workflow.to_dict())

    def _update_workflow(
        self,
        environ: dict[str, Any],
        workflow_id: str,
    ) -> _Response:
        payload = self._read_json_object(environ)
        if "id" not in payload:
            payload = {**payload, "id": workflow_id}
        workflow = self.service.update_workflow(
            workflow_id,
            payload,
            expected_version=self._if_match_version(environ),
        )
        return self._json_response(200, workflow.to_dict())

    def _list_workflows(self, environ: dict[str, Any]) -> _Response:
        query = self._query(environ)
        limit = self._query_int(query, "limit", 50)
        offset = self._query_int(query, "offset", 0)
        page = self.service.list_workflows(limit=limit, offset=offset)
        return self._json_response(
            200,
            page.to_dict(lambda workflow: workflow.to_dict()),
        )

    def _trigger_run(
        self,
        environ: dict[str, Any],
        workflow_id: str,
    ) -> _Response:
        payload = self._read_json_object(environ, allow_empty=True)
        if "inputs" in payload or "run_id" in payload:
            unknown = sorted(set(payload) - {"inputs", "run_id"})
            if unknown:
                raise ValidationError(
                    "Run request contains unknown field(s)",
                    details={"fields": unknown},
                )
            inputs = payload.get("inputs", {})
            run_id = payload.get("run_id")
        else:
            inputs = payload
            run_id = None
        if inputs is None:
            inputs = {}
        if not isinstance(inputs, dict):
            raise ValidationError(
                "inputs must be a JSON object",
                details={"field": "inputs", "value_type": type(inputs).__name__},
            )
        if run_id is not None and not isinstance(run_id, str):
            raise ValidationError(
                "run_id must be a string",
                details={"field": "run_id", "value_type": type(run_id).__name__},
            )
        run = self.service.run_workflow(workflow_id, inputs, run_id=run_id)
        return self._json_response(201, run.to_dict())

    def _list_runs(self, environ: dict[str, Any]) -> _Response:
        query = self._query(environ)
        limit = self._query_int(query, "limit", 50)
        offset = self._query_int(query, "offset", 0)
        page = self.service.list_runs(
            workflow_id=self._query_value(query, "workflow_id"),
            status=self._query_value(query, "status"),
            started_after=self._query_datetime(query, "started_after"),
            started_before=self._query_datetime(query, "started_before"),
            finished_after=self._query_datetime(query, "finished_after"),
            finished_before=self._query_datetime(query, "finished_before"),
            limit=limit,
            offset=offset,
        )
        return self._json_response(
            200,
            page.to_dict(lambda run: run.to_dict()),
        )

    def _read_json_object(
        self,
        environ: dict[str, Any],
        *,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        raw = self._read_body(environ)
        if not raw:
            if allow_empty:
                return {}
            raise _error_to_raise(
                400,
                "INVALID_JSON",
                "Request body must be a JSON object",
            )
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise _error_to_raise(
                400,
                "INVALID_JSON",
                "Request body must be valid UTF-8 JSON",
            ) from error
        try:
            payload = json.loads(text, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError) as error:
            raise _error_to_raise(
                400,
                "INVALID_JSON",
                "Request body contains invalid JSON",
                details={"reason": str(error)},
            ) from error
        if not isinstance(payload, dict):
            raise ValidationError(
                "Request body must be a JSON object",
                details={"value_type": type(payload).__name__},
            )
        return payload

    def _read_body(self, environ: dict[str, Any]) -> bytes:
        stream = environ.get("wsgi.input")
        if stream is None:
            return b""
        raw_length = environ.get("CONTENT_LENGTH")
        if raw_length in (None, ""):
            data = stream.read(self.max_body_bytes + 1)
            if len(data) > self.max_body_bytes:
                raise _error_to_raise(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    "Request body exceeds the configured size limit",
                    details={"max_body_bytes": self.max_body_bytes},
                )
            return bytes(data)
        try:
            length = int(raw_length)
        except (TypeError, ValueError) as error:
            raise _error_to_raise(
                400,
                "INVALID_CONTENT_LENGTH",
                "Content-Length must be a non-negative integer",
            ) from error
        if length < 0:
            raise _error_to_raise(
                400,
                "INVALID_CONTENT_LENGTH",
                "Content-Length must be a non-negative integer",
            )
        if length > self.max_body_bytes:
            raise _error_to_raise(
                413,
                "PAYLOAD_TOO_LARGE",
                "Request body exceeds the configured size limit",
                details={"max_body_bytes": self.max_body_bytes},
            )
        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            chunk = stream.read(remaining)
            if not chunk:
                break
            chunks.append(bytes(chunk))
            remaining -= len(chunk)
        return b"".join(chunks)

    def _if_match_version(self, environ: dict[str, Any]) -> int | None:
        raw = environ.get("HTTP_IF_MATCH")
        if not isinstance(raw, str) or not raw.strip():
            return None
        value = raw.strip()
        if value.startswith("W/"):
            value = value[2:].strip()
        value = value.strip('"')
        if not value.isdigit():
            raise ValidationError(
                "If-Match must contain a non-negative integer version",
                details={"header": "If-Match"},
            )
        return int(value)

    @staticmethod
    def _query(environ: dict[str, Any]) -> dict[str, list[str]]:
        return parse_qs(
            str(environ.get("QUERY_STRING", "")),
            keep_blank_values=True,
        )

    @staticmethod
    def _query_value(query: dict[str, list[str]], name: str) -> str | None:
        values = query.get(name)
        if not values:
            return None
        value = values[-1]
        return value if value != "" else None

    def _query_int(
        self,
        query: dict[str, list[str]],
        name: str,
        default: int,
    ) -> int:
        value = self._query_value(query, name)
        if value is None:
            return default
        try:
            return int(value, 10)
        except ValueError as error:
            raise ValidationError(
                f"{name} must be an integer",
                details={"field": name, "value": value},
            ) from error

    def _query_datetime(
        self,
        query: dict[str, list[str]],
        name: str,
    ) -> datetime | None:
        value = self._query_value(query, name)
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValidationError(
                f"{name} must be an ISO-8601 timestamp",
                details={"field": name, "value": value},
            ) from error
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _method_not_allowed(allow: str) -> _Response:
        return _error_response(
            405,
            "METHOD_NOT_ALLOWED",
            "Method not allowed",
            headers=(("Allow", allow),),
        )

    @staticmethod
    def _json_response(status_code: int, payload: Any) -> _Response:
        return _Response(status_code=status_code, body=_json_bytes(payload))

    @staticmethod
    def _send(start_response: StartResponse, response: _Response) -> list[bytes]:
        try:
            phrase = HTTPStatus(response.status_code).phrase
        except ValueError:
            phrase = "Response"
        headers = [
            ("X-Content-Type-Options", "nosniff"),
            ("Cache-Control", "no-store"),
        ]
        if response.status_code != 204:
            headers.append(("Content-Type", "application/json; charset=utf-8"))
            headers.append(("Content-Length", str(len(response.body))))
        else:
            headers.append(("Content-Length", "0"))
        headers.extend(response.headers)
        start_response(f"{response.status_code} {phrase}", headers)
        return [response.body] if response.body else []


def _error_to_raise(
    status_code: int,
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
) -> ApplicationError:
    return ApplicationError(
        message,
        code=code,
        details=details,
        status_code=status_code,
    )


def create_wsgi_app(
    service: WorkflowService,
    api_key: str | None = None,
    *,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
) -> FlowForgeWSGIApp:
    """Create the FlowForge WSGI application around an application service."""

    return FlowForgeWSGIApp(
        service,
        api_key=api_key,
        max_body_bytes=max_body_bytes,
    )


__all__ = [
    "DEFAULT_MAX_BODY_BYTES",
    "FlowForgeWSGIApp",
    "create_wsgi_app",
]
