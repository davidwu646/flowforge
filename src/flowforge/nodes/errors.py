"""Structured errors raised by built-in node handlers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..engine.errors import EngineError


class NodeError(EngineError):
    """Base class for built-in node configuration and execution errors."""

    code = "NODE_ERROR"


class NodeConfigError(NodeError):
    """Raised when a built-in node receives invalid configuration."""

    code = "NODE_CONFIG_ERROR"

    def __init__(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)


class NodeExecutionError(NodeError):
    """Raised when a built-in node fails during execution."""

    code = "NODE_EXECUTION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)


class HttpClientError(NodeExecutionError):
    """Base class for structured HTTP request failures."""

    code = "HTTP_REQUEST_ERROR"


class HttpNetworkError(HttpClientError):
    """Raised when an HTTP transport or timeout fails."""

    code = "HTTP_NETWORK_ERROR"

    def __init__(
        self,
        message: str,
        *,
        method: str,
        url: str,
        reason: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        merged: dict[str, Any] = {
            "method": method,
            "url": redact_url(url),
            "reason": reason,
            "timed_out": reason == "timeout",
        }
        if details is not None:
            merged.update(details)
        super().__init__(message, details=merged)


class HttpStatusError(HttpClientError):
    """Raised for a non-2xx HTTP response with a structured error payload."""

    code = "HTTP_STATUS_ERROR"

    def __init__(
        self,
        *,
        method: str,
        url: str,
        status: int,
        body: str,
        response_headers: Mapping[str, str],
    ) -> None:
        self.status = status
        self.response_body = body
        self.response_headers = dict(response_headers)
        super().__init__(
            f"HTTP request failed with status {status}",
            details={
                "method": method,
                "url": redact_url(url),
                "status": status,
                "response_body": body,
                "response_headers": _safe_headers(response_headers),
            },
        )


class UnsafeUrlError(NodeConfigError):
    """Raised when an HTTP target violates SSRF protection rules."""

    code = "UNSAFE_URL"


def redact_url(url: str) -> str:
    """Remove userinfo and query-string secrets from a URL for diagnostics."""

    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return "[REDACTED_URL]"
    hostname = parts.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = hostname if port is None else f"{hostname}:{port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _safe_headers(headers: Mapping[str, str]) -> dict[str, str]:
    sensitive = {"authorization", "proxy-authorization", "cookie", "set-cookie"}
    return {
        key: ("[REDACTED]" if key.lower() in sensitive else value)
        for key, value in headers.items()
    }


sanitize_headers = _safe_headers
