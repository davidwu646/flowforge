"""Dependency-free WSGI authentication, protection, idempotency, and audit middleware."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import math
import re
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from http import HTTPStatus
from typing import Any, Protocol
from urllib.parse import unquote

from ..apiprotection.errors import ApiProtectionError
from ..apiprotection.models import (
    MAX_KEY_LENGTH,
    MAX_SCOPE_LENGTH,
    IdempotencyResult,
    IdempotencyState,
    RateLimitResult,
    compute_request_fingerprint,
)
from ..audit import AuditOutcome
from ..auth.errors import AuthError, ScopeValidationError
from ..auth.models import Principal, scope_satisfies, validate_scope
from ..domain.errors import FlowForgeError

LOGGER = logging.getLogger(__name__)

AUTHORIZATION_HEADER = "Authorization"
API_KEY_HEADER = "X-API-Key"
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
IDEMPOTENCY_REPLAYED_HEADER = "Idempotency-Replayed"
REQUEST_ID_HEADER = "X-Request-ID"
RETRY_AFTER_HEADER = "Retry-After"

AUDIT_ACTION = "http.request"
DEFAULT_AUTH_EXEMPT_PATHS: tuple[str, ...] = ("/health",)
DEFAULT_IDEMPOTENCY_METHODS: tuple[str, ...] = ("POST", "PUT", "PATCH", "DELETE")
DEFAULT_MIDDLEWARE_MAX_BODY_BYTES = 1_048_576

_CACHED_RESPONSE_KIND = "flowforge.wsgi.response.v1"
_METHOD_TOKEN_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Z]+$")
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
_UNCACHED_RESPONSE_HEADERS = _HOP_BY_HOP_HEADERS | frozenset(
    {
        "content-length",
        "idempotency-replayed",
        "x-request-id",
    }
)

StartResponse = Callable[
    [str, list[tuple[str, str]], Any],
    Callable[[bytes], Any],
]
WSGIApplication = Callable[
    [dict[str, Any], StartResponse],
    Iterable[bytes],
]


class ApiKeyAuthenticator(Protocol):
    """Port for API-key verification returning an immutable principal."""

    def verify_api_key(self, api_key: str) -> Principal:
        """Verify a presented key or raise :class:`AuthError`."""


class RateLimitBackend(Protocol):
    """Port for token-bucket or external rate-limit backends."""

    def try_acquire(self, key: str, cost: float = 1.0) -> RateLimitResult:
        """Consume tokens for *key* and return the decision."""


class IdempotencyBackend(Protocol):
    """Port for idempotency-key state stores."""

    def begin(
        self,
        scope: str,
        key: str,
        request_fingerprint: str,
    ) -> IdempotencyResult:
        """Begin or resume an idempotent operation."""

    def complete(
        self,
        scope: str,
        key: str,
        lease: str,
        status: int,
        body: Any = None,
    ) -> IdempotencyResult:
        """Store a completed response for replay."""

    def fail(self, scope: str, key: str, lease: str) -> None:
        """Release an in-progress lease after failure."""


class AuditSink(Protocol):
    """Port for append-only, hash-chained audit logs."""

    def append(
        self,
        actor_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        outcome: AuditOutcome | str,
        request_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> Any:
        """Append one audit event."""


class MiddlewareError(FlowForgeError):
    """Base class for WSGI middleware failures."""

    code = "MIDDLEWARE_ERROR"


class MiddlewareConfigurationError(MiddlewareError, ValueError):
    """Raised when middleware wiring or configuration is invalid."""

    code = "MIDDLEWARE_CONFIGURATION_ERROR"


def _configuration_error(
    message: str,
    *,
    field_name: str,
    value: object | None = None,
) -> MiddlewareConfigurationError:
    details: dict[str, Any] = {"field": field_name}
    if value is not None:
        details["value"] = value
    return MiddlewareConfigurationError(message, details=details)


@lru_cache(maxsize=512)
def _compiled_path_pattern(pattern: str) -> re.Pattern[str]:
    pieces: list[str] = []
    index = 0
    while index < len(pattern):
        character = pattern[index]
        if character == "{":
            end = pattern.find("}", index + 1)
            if end == -1:
                raise _configuration_error(
                    "Path pattern contains an unclosed parameter",
                    field_name="path_pattern",
                    value=pattern,
                )
            name = pattern[index + 1 : end]
            if not name or any(marker in name for marker in "{}/ *"):
                raise _configuration_error(
                    "Path pattern parameter names must be non-empty and contain "
                    "no '/', braces, or '*'",
                    field_name="path_pattern",
                    value=pattern,
                )
            pieces.append("[^/]+")
            index = end + 1
            continue
        if character == "}":
            raise _configuration_error(
                "Path pattern contains an unmatched closing brace",
                field_name="path_pattern",
                value=pattern,
            )
        if character == "*":
            pieces.append(".*")
        else:
            pieces.append(re.escape(character))
        index += 1
    return re.compile("^" + "".join(pieces) + "$")


def _normalize_path_pattern(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _configuration_error(
            "Path patterns must be non-empty strings",
            field_name="path_pattern",
            value=value if isinstance(value, str) else repr(value),
        )
    raw = value.strip()
    if not raw.startswith("/"):
        raise _configuration_error(
            "Path patterns must start with '/'",
            field_name="path_pattern",
            value=raw,
        )
    segments = [segment for segment in raw.split("/") if segment]
    normalized = "/" + "/".join(segments) if segments else "/"
    _compiled_path_pattern(normalized)
    return normalized


def _normalize_request_path(value: object) -> str:
    raw = str(value or "/").strip()
    if not raw:
        raw = "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    segments = [unquote(segment) for segment in raw.split("/") if segment]
    return "/" + "/".join(segments) if segments else "/"


def _matches_pattern(pattern: str, normalized_path: str) -> bool:
    return _compiled_path_pattern(pattern).fullmatch(normalized_path) is not None


def _normalize_http_method(value: object, *, allow_wildcard: bool) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _configuration_error(
            "HTTP method must be a non-empty string",
            field_name="method",
            value=repr(value),
        )
    method = value.strip().upper()
    if allow_wildcard and method == "*":
        return method
    if _METHOD_TOKEN_PATTERN.fullmatch(method) is None:
        raise _configuration_error(
            "HTTP method contains invalid characters",
            field_name="method",
            value=method,
        )
    return method


def _normalize_scope(value: object, *, field_name: str) -> str:
    try:
        return validate_scope(value)
    except ScopeValidationError as error:
        raise _configuration_error(
            "Scope must be a valid FlowForge scope",
            field_name=field_name,
            value=value if isinstance(value, str) else repr(value),
        ) from error


@dataclass(frozen=True, slots=True)
class ScopeRule:
    """Map one HTTP method and path pattern to a required API scope.

    Patterns are normalized like request paths (duplicate and trailing slashes
    are ignored). ``*`` matches any sequence of characters across path
    segments, while ``{name}`` matches exactly one path segment. The method
    may be ``"*"`` to match every method. Rules are evaluated in order.
    """

    method: str
    path_pattern: str
    scope: str

    def __post_init__(self) -> None:
        normalized_method = _normalize_http_method(
            self.method,
            allow_wildcard=True,
        )
        normalized_pattern = _normalize_path_pattern(self.path_pattern)
        normalized_scope = _normalize_scope(self.scope, field_name="scope")
        object.__setattr__(self, "method", normalized_method)
        object.__setattr__(self, "path_pattern", normalized_pattern)
        object.__setattr__(self, "scope", normalized_scope)

    def matches(self, method: str, path: str) -> bool:
        """Return whether this rule matches a normalized HTTP request."""

        normalized_method = _normalize_http_method(method, allow_wildcard=False)
        if self.method != "*" and self.method != normalized_method:
            return False
        return _matches_pattern(
            self.path_pattern,
            _normalize_request_path(path),
        )


DEFAULT_SCOPE_RULES: tuple[ScopeRule, ...] = (
    ScopeRule("GET", "/api/v1/nodes", "nodes:read"),
    ScopeRule("GET", "/api/v1/schedules", "schedules:read"),
    ScopeRule("POST", "/api/v1/schedules", "schedules:write"),
    ScopeRule("GET", "/api/v1/schedules/{schedule_id}", "schedules:read"),
    ScopeRule("DELETE", "/api/v1/schedules/{schedule_id}", "schedules:write"),
    ScopeRule(
        "POST",
        "/api/v1/schedules/{schedule_id}/enable",
        "schedules:write",
    ),
    ScopeRule(
        "POST",
        "/api/v1/schedules/{schedule_id}/disable",
        "schedules:write",
    ),
    ScopeRule(
        "GET",
        "/api/v1/schedules/{schedule_id}/next-run",
        "schedules:read",
    ),
    ScopeRule(
        "GET",
        "/api/v1/schedules/{schedule_id}/next",
        "schedules:read",
    ),
    ScopeRule("GET", "/api/v1/webhooks", "webhooks:read"),
    ScopeRule("POST", "/api/v1/webhooks", "webhooks:write"),
    ScopeRule("GET", "/api/v1/webhooks/endpoints", "webhooks:read"),
    ScopeRule("POST", "/api/v1/webhooks/endpoints", "webhooks:write"),
    ScopeRule("GET", "/api/v1/queue/stats", "queue:read"),
    ScopeRule("GET", "/api/v1/workflows", "workflows:read"),
    ScopeRule("POST", "/api/v1/workflows", "workflows:write"),
    ScopeRule("GET", "/api/v1/workflows/{workflow_id}", "workflows:read"),
    ScopeRule("PUT", "/api/v1/workflows/{workflow_id}", "workflows:write"),
    ScopeRule("DELETE", "/api/v1/workflows/{workflow_id}", "workflows:write"),
    ScopeRule(
        "POST",
        "/api/v1/workflows/{workflow_id}/runs",
        "workflows:write",
    ),
    ScopeRule(
        "POST",
        "/api/v1/workflows/{workflow_id}/trigger",
        "workflows:write",
    ),
    ScopeRule("GET", "/api/v1/runs", "runs:read"),
    ScopeRule("GET", "/api/v1/runs/{run_id}", "runs:read"),
)


def resolve_required_scope(
    method: str,
    path: str,
    rules: Iterable[ScopeRule] = DEFAULT_SCOPE_RULES,
    *,
    default_scope: str | None = None,
) -> str | None:
    """Resolve the required scope for a request, returning ``None`` when unmapped."""

    normalized_method = _normalize_http_method(method, allow_wildcard=False)
    normalized_path = _normalize_request_path(path)
    fallback = (
        None
        if default_scope is None
        else _normalize_scope(default_scope, field_name="default_scope")
    )
    for rule in rules:
        if not isinstance(rule, ScopeRule):
            raise _configuration_error(
                "scope_rules entries must be ScopeRule instances",
                field_name="scope_rules",
                value=type(rule).__name__,
            )
        if rule.matches(normalized_method, normalized_path):
            return rule.scope
    return fallback


def _normalize_bool(value: object, *, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise _configuration_error(
            f"MiddlewareConfig.{field_name} must be a boolean",
            field_name=field_name,
            value=repr(value),
        )
    return value


def _normalize_path_list(
    values: object,
    *,
    field_name: str,
) -> tuple[str, ...]:
    if isinstance(values, str):
        raw_values: tuple[object, ...] = (values,)
    elif isinstance(values, (bytes, bytearray)) or not isinstance(values, Iterable):
        raise _configuration_error(
            f"MiddlewareConfig.{field_name} must be an iterable of path patterns",
            field_name=field_name,
            value=type(values).__name__,
        )
    else:
        raw_values = tuple(values)
    normalized: list[str] = []
    for raw in raw_values:
        try:
            pattern = _normalize_path_pattern(raw)
        except MiddlewareConfigurationError as error:
            raise _configuration_error(
                f"MiddlewareConfig.{field_name} contains an invalid path pattern",
                field_name=field_name,
                value=raw if isinstance(raw, str) else repr(raw),
            ) from error
        if pattern not in normalized:
            normalized.append(pattern)
    return tuple(normalized)


def _normalize_idempotency_methods(values: object) -> tuple[str, ...]:
    if isinstance(values, str):
        raw_values: tuple[object, ...] = (values,)
    elif isinstance(values, (bytes, bytearray)) or not isinstance(values, Iterable):
        raise _configuration_error(
            "MiddlewareConfig.idempotency_methods must be an iterable of HTTP methods",
            field_name="idempotency_methods",
            value=type(values).__name__,
        )
    else:
        raw_values = tuple(values)
    normalized: list[str] = []
    for raw in raw_values:
        method = _normalize_http_method(raw, allow_wildcard=False)
        if method not in normalized:
            normalized.append(method)
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class MiddlewareConfig:
    """Immutable switches and routing policy for :class:`FlowForgeMiddleware`."""

    auth_enabled: bool = True
    rate_limit_enabled: bool = True
    idempotency_enabled: bool = True
    audit_enabled: bool = True
    auth_exempt_paths: tuple[str, ...] = DEFAULT_AUTH_EXEMPT_PATHS
    scope_rules: tuple[ScopeRule, ...] = DEFAULT_SCOPE_RULES
    default_scope: str | None = None
    idempotency_methods: tuple[str, ...] = DEFAULT_IDEMPOTENCY_METHODS
    max_body_bytes: int = DEFAULT_MIDDLEWARE_MAX_BODY_BYTES

    def __post_init__(self) -> None:
        for field_name in (
            "auth_enabled",
            "rate_limit_enabled",
            "idempotency_enabled",
            "audit_enabled",
        ):
            object.__setattr__(
                self,
                field_name,
                _normalize_bool(getattr(self, field_name), field_name=field_name),
            )
        object.__setattr__(
            self,
            "auth_exempt_paths",
            _normalize_path_list(
                self.auth_exempt_paths,
                field_name="auth_exempt_paths",
            ),
        )
        if isinstance(self.scope_rules, (str, bytes, bytearray)) or not isinstance(
            self.scope_rules,
            Iterable,
        ):
            raise _configuration_error(
                "MiddlewareConfig.scope_rules must be an iterable of ScopeRule",
                field_name="scope_rules",
                value=type(self.scope_rules).__name__,
            )
        rules = tuple(self.scope_rules)
        if any(not isinstance(rule, ScopeRule) for rule in rules):
            raise _configuration_error(
                "MiddlewareConfig.scope_rules entries must be ScopeRule instances",
                field_name="scope_rules",
            )
        object.__setattr__(self, "scope_rules", rules)
        if self.default_scope is not None:
            object.__setattr__(
                self,
                "default_scope",
                _normalize_scope(self.default_scope, field_name="default_scope"),
            )
        object.__setattr__(
            self,
            "idempotency_methods",
            _normalize_idempotency_methods(self.idempotency_methods),
        )
        if (
            isinstance(self.max_body_bytes, bool)
            or not isinstance(self.max_body_bytes, int)
            or self.max_body_bytes <= 0
        ):
            raise _configuration_error(
                "MiddlewareConfig.max_body_bytes must be a positive integer",
                field_name="max_body_bytes",
                value=repr(self.max_body_bytes),
            )


@dataclass(frozen=True, slots=True)
class _Response:
    status_code: int
    body: bytes = b""
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _RequestInfo:
    request_id: str
    method: str
    path: str
    query_string: str


@dataclass(frozen=True, slots=True)
class _PendingIdempotency:
    scope: str
    key: str
    lease: str


class _RequestRejection(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
        headers: tuple[tuple[str, str], ...] = (),
        outcome: AuditOutcome = AuditOutcome.DENIED,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = {} if details is None else dict(details)
        self.headers = headers
        self.outcome = outcome
        self.metadata = {} if metadata is None else dict(metadata)


@dataclass(slots=True)
class _ResponseCollector:
    status_line: str | None = None
    headers: list[tuple[str, str]] = field(default_factory=list)
    chunks: list[bytes] = field(default_factory=list)

    def start_response(
        self,
        status: str,
        response_headers: list[tuple[str, str]],
        exc_info: Any = None,
    ) -> Callable[[bytes], Any]:
        if not isinstance(status, str) or not status.strip():
            raise RuntimeError("WSGI status must be a non-empty string")
        if self.status_line is not None and exc_info is None:
            raise RuntimeError("start_response called more than once")
        if not isinstance(response_headers, (list, tuple)):
            raise RuntimeError("WSGI response headers must be a list of pairs")
        normalized_headers: list[tuple[str, str]] = []
        for raw_header in response_headers:
            if (
                not isinstance(raw_header, (list, tuple))
                or len(raw_header) != 2
                or not isinstance(raw_header[0], str)
                or not isinstance(raw_header[1], str)
            ):
                raise RuntimeError("WSGI response headers must contain string pairs")
            normalized_headers.append((raw_header[0], raw_header[1]))
        if exc_info is not None:
            self.chunks.clear()
        self.status_line = status.strip()
        self.headers = normalized_headers
        return self.write

    def write(self, data: bytes) -> None:
        self.add_chunk(data)

    def add_chunk(self, data: object) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("WSGI applications must yield bytes")
        self.chunks.append(bytes(data))

    def to_response(self) -> _Response:
        if self.status_line is None:
            raise RuntimeError("WSGI application did not call start_response")
        status_token = self.status_line.split(None, 1)[0]
        if not status_token.isdigit():
            raise RuntimeError("WSGI status line is invalid")
        status_code = int(status_token)
        if not 100 <= status_code <= 599:
            raise RuntimeError("WSGI status code is out of range")
        return _Response(
            status_code=status_code,
            body=b"".join(self.chunks),
            headers=tuple(self.headers),
        )


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    details: Mapping[str, Any] | None = None,
    headers: tuple[tuple[str, str], ...] = (),
) -> _Response:
    payload = {
        "error": {
            "code": code,
            "message": message,
            "details": {} if details is None else dict(details),
        }
    }
    return _Response(
        status_code=status_code,
        body=_json_bytes(payload),
        headers=headers
        + (("Content-Type", "application/json; charset=utf-8"),),
    )


def _get_header(environ: Mapping[str, Any], name: str) -> str | None:
    wsgi_name = "HTTP_" + name.upper().replace("-", "_")
    for candidate in (wsgi_name, name, name.lower()):
        value = environ.get(candidate)
        if value is not None:
            return value if isinstance(value, str) else None
    return None


def _request_method(environ: Mapping[str, Any]) -> tuple[str, bool]:
    raw_method = environ.get("REQUEST_METHOD", "GET")
    if raw_method in (None, ""):
        return "GET", True
    try:
        return _normalize_http_method(raw_method, allow_wildcard=False), True
    except MiddlewareConfigurationError:
        return "INVALID", False


def _extract_api_keys(environ: Mapping[str, Any]) -> tuple[str, ...]:
    candidates: list[str] = []
    header_key = _get_header(environ, API_KEY_HEADER)
    if header_key is not None:
        candidate = header_key.strip()
        if candidate:
            candidates.append(candidate)

    authorization = _get_header(environ, AUTHORIZATION_HEADER)
    if authorization is not None:
        parts = authorization.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            credential = parts[1].strip()
            if credential and not any(character.isspace() for character in credential):
                candidates.append(credential)
    return tuple(candidates)


def _principal_has_scope(principal: object, required_scope: str) -> bool:
    checker = getattr(principal, "has_scope", None)
    if callable(checker):
        try:
            return bool(checker(required_scope))
        except ScopeValidationError:
            return False
    scopes = getattr(principal, "scopes", ())
    try:
        return any(
            scope_satisfies(str(scope), required_scope)
            for scope in scopes
        )
    except ScopeValidationError:
        return False


def _actor_id(principal: object | None) -> str:
    if principal is None:
        return "anonymous"
    principal_id = getattr(principal, "principal_id", None)
    if isinstance(principal_id, str) and principal_id.strip():
        return principal_id
    return "authenticated"


def _rate_limit_key(
    environ: Mapping[str, Any],
    principal: object | None,
) -> str:
    if principal is not None:
        principal_id = getattr(principal, "principal_id", None)
        raw = (
            principal_id.strip()
            if isinstance(principal_id, str) and principal_id.strip()
            else "authenticated"
        )
    else:
        remote_addr = environ.get("REMOTE_ADDR")
        if isinstance(remote_addr, str) and remote_addr.strip():
            raw = f"anonymous:{remote_addr.strip()}"
        else:
            raw = "anonymous"
    if len(raw) > 255:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return f"sha256:{digest}"
    return raw


def _retry_after_seconds(value: object) -> int:
    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 1
    if not math.isfinite(numeric) or numeric <= 0.0:
        return 1
    return max(1, math.ceil(numeric))


def _validate_idempotency_key(value: str) -> str:
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > MAX_KEY_LENGTH
        or any(ord(character) < 32 or ord(character) == 127 for character in normalized)
    ):
        raise _RequestRejection(
            400,
            "INVALID_IDEMPOTENCY_KEY",
            "Idempotency-Key header is invalid",
            details={
                "header": IDEMPOTENCY_KEY_HEADER,
                "max_length": MAX_KEY_LENGTH,
            },
            outcome=AuditOutcome.FAILURE,
            metadata={"reason": "invalid_idempotency_key"},
        )
    return normalized


def _buffer_request_body(
    environ: dict[str, Any],
    max_body_bytes: int,
) -> bytes:
    stream = environ.get("wsgi.input")
    if stream is None:
        return b""
    raw_length = environ.get("CONTENT_LENGTH")
    if raw_length in (None, ""):
        try:
            data = stream.read(max_body_bytes + 1)
            body = bytes(data)
        except Exception as error:
            raise _RequestRejection(
                400,
                "INVALID_REQUEST_BODY",
                "Request body could not be read",
                outcome=AuditOutcome.FAILURE,
            ) from error
        if len(data) > max_body_bytes:
            raise _RequestRejection(
                413,
                "PAYLOAD_TOO_LARGE",
                "Request body exceeds the configured size limit",
                details={"max_body_bytes": max_body_bytes},
                outcome=AuditOutcome.FAILURE,
                metadata={"reason": "payload_too_large"},
            )
    else:
        try:
            length = int(raw_length)
        except (TypeError, ValueError) as error:
            raise _RequestRejection(
                400,
                "INVALID_CONTENT_LENGTH",
                "Content-Length must be a non-negative integer",
                outcome=AuditOutcome.FAILURE,
            ) from error
        if length < 0:
            raise _RequestRejection(
                400,
                "INVALID_CONTENT_LENGTH",
                "Content-Length must be a non-negative integer",
                outcome=AuditOutcome.FAILURE,
            )
        if length > max_body_bytes:
            raise _RequestRejection(
                413,
                "PAYLOAD_TOO_LARGE",
                "Request body exceeds the configured size limit",
                details={"max_body_bytes": max_body_bytes},
                outcome=AuditOutcome.FAILURE,
                metadata={"reason": "payload_too_large"},
            )
        chunks: list[bytes] = []
        remaining = length
        try:
            while remaining > 0:
                chunk = stream.read(remaining)
                if not chunk:
                    break
                chunks.append(bytes(chunk))
                remaining -= len(chunk)
        except Exception as error:
            raise _RequestRejection(
                400,
                "INVALID_REQUEST_BODY",
                "Request body could not be read",
                outcome=AuditOutcome.FAILURE,
            ) from error
        body = b"".join(chunks)

    environ["wsgi.input"] = io.BytesIO(body)
    environ["CONTENT_LENGTH"] = str(len(body))
    return body


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value}")


def _compute_fingerprint(
    method: str,
    path: str,
    query_string: str,
    raw_body: bytes,
) -> str:
    target = f"{path}?{query_string}" if query_string else path
    raw_digest = hashlib.sha256(raw_body).hexdigest()
    body_value: Any
    if not raw_body:
        body_value = None
    else:
        try:
            body_value = json.loads(
                raw_body.decode("utf-8"),
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
            body_value = f"sha256:{raw_digest}"
    try:
        return compute_request_fingerprint(method, target, body_value)
    except ApiProtectionError:
        return compute_request_fingerprint(
            method,
            target,
            f"sha256:{raw_digest}",
        )


def _idempotency_scope(
    environ: Mapping[str, Any],
    principal: object | None,
) -> str:
    raw = _rate_limit_key(environ, principal)
    if len(raw) > MAX_SCOPE_LENGTH:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return f"sha256:{digest}"
    return raw


def _state_matches(state: object, expected: IdempotencyState) -> bool:
    return (
        state is expected
        or state == expected
        or state == expected.value
    )


def _serialize_cached_response(response: _Response) -> dict[str, Any]:
    headers = [
        [name, value]
        for name, value in response.headers
        if name.lower() not in _UNCACHED_RESPONSE_HEADERS
    ]
    return {
        "kind": _CACHED_RESPONSE_KIND,
        "status": response.status_code,
        "body_base64": base64.b64encode(response.body).decode("ascii"),
        "headers": headers,
    }


def _response_from_idempotency(result: IdempotencyResult) -> _Response:
    status = result.status
    if (
        isinstance(status, bool)
        or not isinstance(status, int)
        or not 100 <= status <= 599
    ):
        raise ValueError("Cached idempotent response has an invalid status")
    cached_body = result.body
    headers: list[tuple[str, str]] = []
    if (
        isinstance(cached_body, Mapping)
        and cached_body.get("kind") == _CACHED_RESPONSE_KIND
    ):
        encoded = cached_body.get("body_base64")
        if not isinstance(encoded, str):
            raise ValueError("Cached idempotent response body is invalid")
        body = base64.b64decode(encoded.encode("ascii"), validate=True)
        raw_headers = cached_body.get("headers", ())
        if not isinstance(raw_headers, (list, tuple)):
            raise ValueError("Cached idempotent response headers are invalid")
        for raw_header in raw_headers:
            if (
                not isinstance(raw_header, (list, tuple))
                or len(raw_header) != 2
                or not isinstance(raw_header[0], str)
                or not isinstance(raw_header[1], str)
            ):
                raise ValueError("Cached idempotent response headers are invalid")
            if raw_header[0].lower() in _HOP_BY_HOP_HEADERS:
                continue
            headers.append((raw_header[0], raw_header[1]))
    elif cached_body is None:
        body = b""
    elif isinstance(cached_body, (bytes, bytearray, memoryview)):
        body = bytes(cached_body)
    elif isinstance(cached_body, str):
        body = cached_body.encode("utf-8")
    else:
        try:
            body = _json_bytes(cached_body)
        except (TypeError, ValueError) as error:
            raise ValueError("Cached idempotent response body is not JSON serializable") from error
        headers.append(("Content-Type", "application/json; charset=utf-8"))
    return _Response(
        status_code=status,
        body=body,
        headers=tuple(headers),
    )


def _outcome_for_status(status_code: int) -> AuditOutcome:
    if 200 <= status_code < 400:
        return AuditOutcome.SUCCESS
    if status_code in {401, 403, 429}:
        return AuditOutcome.DENIED
    return AuditOutcome.FAILURE


class FlowForgeMiddleware:
    """WSGI middleware composing API-key auth, rate limiting, idempotency, and audit.

    The middleware wraps any WSGI application. Enabled layers require their
    injected component at construction time, and routes without a matching
    :class:`ScopeRule` fail closed unless ``MiddlewareConfig.default_scope`` is
    configured. Authentication failures are intentionally indistinguishable
    to avoid revealing whether a key exists.
    """

    def __init__(
        self,
        app: WSGIApplication,
        *,
        auth: ApiKeyAuthenticator | None = None,
        rate_limiter: RateLimitBackend | None = None,
        idempotency_store: IdempotencyBackend | None = None,
        audit_log: AuditSink | None = None,
        config: MiddlewareConfig | None = None,
    ) -> None:
        if not callable(app):
            raise TypeError("app must be callable")
        if config is None:
            resolved_config = MiddlewareConfig()
        elif isinstance(config, MiddlewareConfig):
            resolved_config = config
        else:
            raise TypeError("config must be a MiddlewareConfig or None")

        verify_api_key: Callable[[str], Principal] | None = None
        if resolved_config.auth_enabled:
            if auth is None:
                raise _configuration_error(
                    "auth is required when auth_enabled is True",
                    field_name="auth",
                )
            candidate = getattr(auth, "verify_api_key", None)
            if not callable(candidate):
                candidate = getattr(auth, "authenticate", None)
            if not callable(candidate):
                raise _configuration_error(
                    "auth must provide verify_api_key() or authenticate()",
                    field_name="auth",
                    value=type(auth).__name__,
                )
            verify_api_key = candidate

        if resolved_config.rate_limit_enabled:
            if rate_limiter is None:
                raise _configuration_error(
                    "rate_limiter is required when rate_limit_enabled is True",
                    field_name="rate_limiter",
                )
            if not callable(getattr(rate_limiter, "try_acquire", None)):
                raise _configuration_error(
                    "rate_limiter must provide try_acquire()",
                    field_name="rate_limiter",
                    value=type(rate_limiter).__name__,
                )

        if resolved_config.idempotency_enabled:
            if idempotency_store is None:
                raise _configuration_error(
                    "idempotency_store is required when idempotency_enabled is True",
                    field_name="idempotency_store",
                )
            for method_name in ("begin", "complete"):
                if not callable(getattr(idempotency_store, method_name, None)):
                    raise _configuration_error(
                        f"idempotency_store must provide {method_name}()",
                        field_name="idempotency_store",
                        value=type(idempotency_store).__name__,
                    )
            if not callable(getattr(idempotency_store, "fail", None)) and not callable(
                getattr(idempotency_store, "release", None)
            ):
                raise _configuration_error(
                    "idempotency_store must provide fail() or release()",
                    field_name="idempotency_store",
                    value=type(idempotency_store).__name__,
                )

        if resolved_config.audit_enabled:
            if audit_log is None:
                raise _configuration_error(
                    "audit_log is required when audit_enabled is True",
                    field_name="audit_log",
                )
            if not callable(getattr(audit_log, "append", None)):
                raise _configuration_error(
                    "audit_log must provide append()",
                    field_name="audit_log",
                    value=type(audit_log).__name__,
                )

        self.app = app
        self.config = resolved_config
        self.auth = auth
        self.rate_limiter = rate_limiter
        self.idempotency_store = idempotency_store
        self.audit_log = audit_log
        self._verify_api_key = verify_api_key

    def __call__(
        self,
        environ: dict[str, Any],
        start_response: StartResponse,
    ) -> Iterable[bytes]:
        started_at = time.monotonic()
        request_id = uuid.uuid4().hex
        method, valid_method = _request_method(environ)
        path = _normalize_request_path(environ.get("PATH_INFO", "/"))
        raw_query = environ.get("QUERY_STRING", "")
        query_string = raw_query if isinstance(raw_query, str) else str(raw_query or "")
        request = _RequestInfo(
            request_id=request_id,
            method=method,
            path=path,
            query_string=query_string,
        )
        environ["flowforge.request_id"] = request_id
        environ["flowforge.principal"] = None
        environ["flowforge.required_scope"] = None

        principal: object | None = None
        required_scope: str | None = None
        pending_idempotency: _PendingIdempotency | None = None
        response: _Response | None = None
        replayed = False
        outcome_override: AuditOutcome | None = None
        extra_metadata: dict[str, Any] = {}

        try:
            try:
                if not valid_method:
                    raise _RequestRejection(
                        400,
                        "INVALID_REQUEST_METHOD",
                        "HTTP method is invalid",
                        outcome=AuditOutcome.FAILURE,
                        metadata={"reason": "invalid_method"},
                    )
                if self.config.auth_enabled and not self._is_auth_exempt(path):
                    principal = self._authenticate_request(environ)
                    if principal is None:
                        raise _RequestRejection(
                            401,
                            "UNAUTHORIZED",
                            "Missing or invalid API key",
                            headers=(("WWW-Authenticate", "Bearer"),),
                            outcome=AuditOutcome.DENIED,
                            metadata={"reason": "unauthenticated"},
                        )
                    environ["flowforge.principal"] = principal
                    required_scope = resolve_required_scope(
                        method,
                        path,
                        self.config.scope_rules,
                        default_scope=self.config.default_scope,
                    )
                    if required_scope is None:
                        raise _RequestRejection(
                            403,
                            "ROUTE_NOT_ALLOWED",
                            "Route is not permitted for API access",
                            outcome=AuditOutcome.DENIED,
                            metadata={"reason": "route_not_allowed"},
                        )
                    if not _principal_has_scope(principal, required_scope):
                        raise _RequestRejection(
                            403,
                            "INSUFFICIENT_SCOPE",
                            "Insufficient scope",
                            details={"required_scope": required_scope},
                            outcome=AuditOutcome.DENIED,
                            metadata={"required_scope": required_scope},
                        )
                    environ["flowforge.required_scope"] = required_scope

                if self.config.rate_limit_enabled:
                    identity = _rate_limit_key(environ, principal)
                    decision = self._acquire_rate_limit(identity)
                    if not decision.allowed:
                        retry_after = _retry_after_seconds(
                            decision.retry_after_seconds
                        )
                        raise _RequestRejection(
                            429,
                            "RATE_LIMITED",
                            "Rate limit exceeded",
                            details={"retry_after_seconds": retry_after},
                            headers=((RETRY_AFTER_HEADER, str(retry_after)),),
                            outcome=AuditOutcome.DENIED,
                            metadata={"retry_after_seconds": retry_after},
                        )

                if (
                    self.config.idempotency_enabled
                    and method in self.config.idempotency_methods
                ):
                    raw_key = _get_header(environ, IDEMPOTENCY_KEY_HEADER)
                    if raw_key is not None:
                        idempotency_key = _validate_idempotency_key(raw_key)
                        raw_body = _buffer_request_body(
                            environ,
                            self.config.max_body_bytes,
                        )
                        fingerprint = _compute_fingerprint(
                            method,
                            path,
                            query_string,
                            raw_body,
                        )
                        scope = _idempotency_scope(environ, principal)
                        begun = self._begin_idempotency(
                            scope,
                            idempotency_key,
                            fingerprint,
                        )
                        if _state_matches(begun.state, IdempotencyState.NEW):
                            lease = begun.lease
                            if not isinstance(lease, str) or not lease:
                                raise _RequestRejection(
                                    503,
                                    "IDEMPOTENCY_UNAVAILABLE",
                                    "Idempotency service is unavailable",
                                    outcome=AuditOutcome.FAILURE,
                                    metadata={"reason": "idempotency_unavailable"},
                                )
                            pending_idempotency = _PendingIdempotency(
                                scope=scope,
                                key=idempotency_key,
                                lease=lease,
                            )
                        elif _state_matches(begun.state, IdempotencyState.COMPLETED):
                            response = _response_from_idempotency(begun)
                            replayed = True
                            extra_metadata["idempotent_replay"] = True
                        elif _state_matches(begun.state, IdempotencyState.CONFLICT):
                            raise _RequestRejection(
                                409,
                                "IDEMPOTENCY_CONFLICT",
                                "Idempotency-Key was reused with a different request",
                                outcome=AuditOutcome.DENIED,
                                metadata={"idempotency_result": "conflict"},
                            )
                        elif _state_matches(
                            begun.state,
                            IdempotencyState.IN_PROGRESS,
                        ):
                            retry_after = _retry_after_seconds(
                                begun.retry_after_seconds
                            )
                            raise _RequestRejection(
                                409,
                                "IDEMPOTENCY_IN_PROGRESS",
                                "A request with this Idempotency-Key is still in progress",
                                details={"retry_after_seconds": retry_after},
                                headers=((RETRY_AFTER_HEADER, str(retry_after)),),
                                outcome=AuditOutcome.DENIED,
                                metadata={
                                    "idempotency_result": "in_progress",
                                    "retry_after_seconds": retry_after,
                                },
                            )
                        else:
                            raise _RequestRejection(
                                503,
                                "IDEMPOTENCY_UNAVAILABLE",
                                "Idempotency service is unavailable",
                                outcome=AuditOutcome.FAILURE,
                                metadata={"reason": "idempotency_unavailable"},
                            )

                if response is None:
                    response = self._invoke_application(environ)
            except _RequestRejection as rejection:
                if pending_idempotency is not None:
                    self._release_idempotency(pending_idempotency)
                    pending_idempotency = None
                response = _error_response(
                    rejection.status_code,
                    rejection.code,
                    rejection.message,
                    details=rejection.details,
                    headers=rejection.headers,
                )
                outcome_override = rejection.outcome
                extra_metadata.update(rejection.metadata)
            except Exception:
                if pending_idempotency is not None:
                    self._release_idempotency(pending_idempotency)
                    pending_idempotency = None
                LOGGER.exception("Unhandled error in FlowForge middleware")
                response = _error_response(
                    500,
                    "INTERNAL_ERROR",
                    "Internal server error",
                )
                outcome_override = AuditOutcome.FAILURE
        except BaseException:
            if pending_idempotency is not None:
                self._release_idempotency(pending_idempotency)
            raise

        if response is None:
            response = _error_response(
                500,
                "INTERNAL_ERROR",
                "Internal server error",
            )
            outcome_override = AuditOutcome.FAILURE

        if pending_idempotency is not None:
            if response.status_code < 500:
                self._complete_idempotency(pending_idempotency, response)
            else:
                self._release_idempotency(pending_idempotency)

        self._record_audit(
            request=request,
            principal=principal,
            required_scope=required_scope,
            response=response,
            started_at=started_at,
            outcome_override=outcome_override,
            extra_metadata=extra_metadata,
        )
        return self._send(
            start_response,
            response,
            request_id=request_id,
            replayed=replayed,
        )

    def _is_auth_exempt(self, normalized_path: str) -> bool:
        return any(
            _matches_pattern(pattern, normalized_path)
            for pattern in self.config.auth_exempt_paths
        )

    def _authenticate_request(self, environ: Mapping[str, Any]) -> object | None:
        credentials = _extract_api_keys(environ)
        if not credentials or self._verify_api_key is None:
            return None
        for credential in credentials:
            try:
                principal = self._verify_api_key(credential)
            except AuthError:
                continue
            except Exception as error:
                LOGGER.warning("API-key verification backend failed")
                raise _RequestRejection(
                    503,
                    "AUTH_UNAVAILABLE",
                    "Authentication service is unavailable",
                    outcome=AuditOutcome.FAILURE,
                    metadata={"reason": "auth_unavailable"},
                ) from error
            if principal is None:
                continue
            if getattr(principal, "enabled", True) is False:
                continue
            return principal
        return None

    def _acquire_rate_limit(self, identity: str) -> RateLimitResult:
        if self.rate_limiter is None:
            raise _RequestRejection(
                503,
                "PROTECTION_UNAVAILABLE",
                "API protection service is unavailable",
                outcome=AuditOutcome.FAILURE,
            )
        try:
            return self.rate_limiter.try_acquire(identity)
        except ApiProtectionError as error:
            LOGGER.warning("Rate limiter rejected or failed request")
            raise _RequestRejection(
                503,
                "PROTECTION_UNAVAILABLE",
                "API protection service is unavailable",
                outcome=AuditOutcome.FAILURE,
                metadata={"reason": "rate_limit_unavailable"},
            ) from error
        except Exception as error:
            LOGGER.warning("Rate limiter backend failed")
            raise _RequestRejection(
                503,
                "PROTECTION_UNAVAILABLE",
                "API protection service is unavailable",
                outcome=AuditOutcome.FAILURE,
                metadata={"reason": "rate_limit_unavailable"},
            ) from error

    def _begin_idempotency(
        self,
        scope: str,
        key: str,
        fingerprint: str,
    ) -> IdempotencyResult:
        if self.idempotency_store is None:
            raise _RequestRejection(
                503,
                "IDEMPOTENCY_UNAVAILABLE",
                "Idempotency service is unavailable",
                outcome=AuditOutcome.FAILURE,
            )
        try:
            return self.idempotency_store.begin(scope, key, fingerprint)
        except ApiProtectionError as error:
            LOGGER.warning("Idempotency backend rejected or failed request")
            raise _RequestRejection(
                503,
                "IDEMPOTENCY_UNAVAILABLE",
                "Idempotency service is unavailable",
                outcome=AuditOutcome.FAILURE,
                metadata={"reason": "idempotency_unavailable"},
            ) from error
        except Exception as error:
            LOGGER.warning("Idempotency backend failed")
            raise _RequestRejection(
                503,
                "IDEMPOTENCY_UNAVAILABLE",
                "Idempotency service is unavailable",
                outcome=AuditOutcome.FAILURE,
                metadata={"reason": "idempotency_unavailable"},
            ) from error

    def _complete_idempotency(
        self,
        pending: _PendingIdempotency,
        response: _Response,
    ) -> None:
        if self.idempotency_store is None:
            return
        try:
            self.idempotency_store.complete(
                pending.scope,
                pending.key,
                pending.lease,
                response.status_code,
                _serialize_cached_response(response),
            )
        except Exception:
            LOGGER.warning("Failed to persist idempotent response")

    def _release_idempotency(self, pending: _PendingIdempotency) -> None:
        if self.idempotency_store is None:
            return
        try:
            fail = getattr(self.idempotency_store, "fail", None)
            if callable(fail):
                fail(pending.scope, pending.key, pending.lease)
                return
            release = getattr(self.idempotency_store, "release", None)
            if callable(release):
                release(pending.scope, pending.key, pending.lease)
        except Exception:
            LOGGER.warning("Failed to release idempotency lease")

    def _invoke_application(self, environ: dict[str, Any]) -> _Response:
        collector = _ResponseCollector()
        try:
            iterator = iter(self.app(environ, collector.start_response))
            try:
                for chunk in iterator:
                    collector.add_chunk(chunk)
            finally:
                close = getattr(iterator, "close", None)
                if callable(close):
                    close()
            return collector.to_response()
        except Exception:
            LOGGER.exception("Unhandled error in downstream WSGI application")
            return _error_response(500, "INTERNAL_ERROR", "Internal server error")

    def _record_audit(
        self,
        *,
        request: _RequestInfo,
        principal: object | None,
        required_scope: str | None,
        response: _Response,
        started_at: float,
        outcome_override: AuditOutcome | None,
        extra_metadata: Mapping[str, Any],
    ) -> None:
        if not self.config.audit_enabled or self.audit_log is None:
            return
        metadata: dict[str, Any] = {
            "method": request.method,
            "path": request.path[:512],
            "status_code": response.status_code,
            "duration_ms": round(max(0.0, time.monotonic() - started_at) * 1000.0, 3),
            "authenticated": principal is not None,
        }
        if required_scope is not None:
            metadata["required_scope"] = required_scope
        for key, value in extra_metadata.items():
            if key not in metadata:
                metadata[key] = value
        outcome = (
            outcome_override
            if outcome_override is not None
            else _outcome_for_status(response.status_code)
        )
        resource_path = request.path[:512] or "/"
        try:
            self.audit_log.append(
                _actor_id(principal),
                AUDIT_ACTION,
                "http_request",
                f"{request.method} {resource_path}"[:512],
                outcome,
                request_id=request.request_id,
                metadata=metadata,
            )
        except Exception:
            LOGGER.warning("Failed to append HTTP request audit event")

    @staticmethod
    def _send(
        start_response: StartResponse,
        response: _Response,
        *,
        request_id: str,
        replayed: bool,
    ) -> Iterable[bytes]:
        headers: list[tuple[str, str]] = []
        has_nosniff = False
        has_cache_control = False
        for name, value in response.headers:
            lower_name = name.lower()
            if lower_name in _HOP_BY_HOP_HEADERS or lower_name in {
                "content-length",
                "idempotency-replayed",
                "x-request-id",
            }:
                continue
            if lower_name == "x-content-type-options":
                has_nosniff = True
            elif lower_name == "cache-control":
                has_cache_control = True
            headers.append((name, value))
        if not has_nosniff:
            headers.append(("X-Content-Type-Options", "nosniff"))
        if not has_cache_control:
            headers.append(("Cache-Control", "no-store"))
        headers.append((REQUEST_ID_HEADER, request_id))
        if replayed:
            headers.append((IDEMPOTENCY_REPLAYED_HEADER, "true"))
        body = (
            b""
            if response.status_code in {204, 304}
            or 100 <= response.status_code < 200
            else response.body
        )
        headers.append(("Content-Length", str(len(body))))
        try:
            phrase = HTTPStatus(response.status_code).phrase
        except ValueError:
            phrase = "Response"
        start_response(f"{response.status_code} {phrase}", headers)
        return [body] if body else []


def create_middleware(
    app: WSGIApplication,
    *,
    auth: ApiKeyAuthenticator | None = None,
    rate_limiter: RateLimitBackend | None = None,
    idempotency_store: IdempotencyBackend | None = None,
    audit_log: AuditSink | None = None,
    config: MiddlewareConfig | None = None,
) -> FlowForgeMiddleware:
    """Create the FlowForge middleware around an arbitrary WSGI application."""

    return FlowForgeMiddleware(
        app,
        auth=auth,
        rate_limiter=rate_limiter,
        idempotency_store=idempotency_store,
        audit_log=audit_log,
        config=config,
    )


__all__ = [
    "API_KEY_HEADER",
    "AUDIT_ACTION",
    "AUTHORIZATION_HEADER",
    "DEFAULT_AUTH_EXEMPT_PATHS",
    "DEFAULT_IDEMPOTENCY_METHODS",
    "DEFAULT_MIDDLEWARE_MAX_BODY_BYTES",
    "DEFAULT_SCOPE_RULES",
    "FlowForgeMiddleware",
    "IDEMPOTENCY_KEY_HEADER",
    "IDEMPOTENCY_REPLAYED_HEADER",
    "MiddlewareConfig",
    "MiddlewareConfigurationError",
    "MiddlewareError",
    "REQUEST_ID_HEADER",
    "RETRY_AFTER_HEADER",
    "ScopeRule",
    "create_middleware",
    "resolve_required_scope",
]
