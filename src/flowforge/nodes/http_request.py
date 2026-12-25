"""Standard-library HTTP request node with SSRF and secret safeguards."""

from __future__ import annotations

import ipaddress
import json
import math
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any, Protocol

from ..engine.context import ExecutionContext
from .errors import (
    HttpClientError,
    HttpNetworkError,
    HttpStatusError,
    NodeConfigError,
    NodeExecutionError,
    UnsafeUrlError,
    redact_url,
    sanitize_headers,
)

_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


class HttpResponse(Protocol):
    status: int
    headers: Mapping[str, str]

    def read(self, amt: int | None = None) -> bytes: ...

    def close(self) -> None: ...


class Transport(Protocol):
    """Testing seam: ``transport(request, timeout)`` returns a response."""

    def __call__(
        self,
        request: urllib.request.Request,
        timeout: float,
    ) -> HttpResponse: ...


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, allow_private: bool) -> None:
        super().__init__()
        self._allow_private = allow_private

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        target = urllib.parse.urljoin(req.full_url, newurl)
        validate_http_url(target, allow_private=self._allow_private, resolve_dns=True)
        return super().redirect_request(req, fp, code, msg, headers, target)


class HttpRequestNode:
    """Fetch HTTP(S) resources with injectable opener/transport support."""

    def __init__(
        self,
        *,
        opener: Any = None,
        transport: Transport | None = None,
        allow_private: bool = False,
        max_timeout: float = 300.0,
    ) -> None:
        if opener is not None and transport is not None:
            raise NodeConfigError(
                "http_request accepts either opener or transport, not both",
                details={"field": "opener/transport"},
            )
        if opener is not None and not callable(getattr(opener, "open", None)):
            raise NodeConfigError(
                "http_request opener must provide a callable open() method",
                details={"value_type": type(opener).__name__},
            )
        if transport is not None and not callable(transport):
            raise NodeConfigError(
                "http_request transport must be callable",
                details={"value_type": type(transport).__name__},
            )
        if not isinstance(allow_private, bool):
            raise NodeConfigError(
                "allow_private must be a boolean",
                details={"value": repr(allow_private)},
            )
        if (
            isinstance(max_timeout, bool)
            or not isinstance(max_timeout, (int, float))
            or not math.isfinite(float(max_timeout))
            or float(max_timeout) <= 0
        ):
            raise NodeConfigError(
                "max_timeout must be a positive finite number",
                details={"value": repr(max_timeout)},
            )
        self._opener = opener
        self._transport = transport
        self._allow_private = allow_private
        self._max_timeout = float(max_timeout)

    def __call__(self, context: ExecutionContext) -> dict[str, Any]:
        config = context.config
        method = config.get("method", "GET")
        if not isinstance(method, str) or method.upper() not in _METHODS:
            raise NodeConfigError(
                f"Unsupported HTTP method {method!r}",
                details={"field": "method", "allowed": sorted(_METHODS)},
            )
        method = method.upper()
        url = config.get("url")
        if not isinstance(url, str) or not url.strip():
            raise NodeConfigError(
                "http_request requires a non-empty 'url'",
                details={"field": "url"},
            )
        url = url.strip()
        allow_private = config.get("allow_private", self._allow_private)
        if not isinstance(allow_private, bool):
            raise NodeConfigError(
                "allow_private must be a boolean",
                details={"field": "allow_private", "value": repr(allow_private)},
            )
        validate_http_url(
            url,
            allow_private=allow_private,
            resolve_dns=self._transport is None and self._opener is None,
        )
        timeout = self._validate_timeout(config.get("timeout", 10.0))
        response_mode = config.get("response", config.get("response_type", "auto"))
        if response_mode not in {"json", "text", "auto"}:
            raise NodeConfigError(
                "response must be 'json', 'text', or 'auto'",
                details={"field": "response", "value": repr(response_mode)},
            )
        raise_for_status = config.get("raise_for_status", True)
        if not isinstance(raise_for_status, bool):
            raise NodeConfigError(
                "raise_for_status must be a boolean",
                details={"field": "raise_for_status", "value": repr(raise_for_status)},
            )
        max_bytes = config.get("max_response_bytes", 1_000_000)
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes <= 0
            or max_bytes > 10_000_000
        ):
            raise NodeConfigError(
                "max_response_bytes must be an integer between 1 and 10000000",
                details={"field": "max_response_bytes", "value": repr(max_bytes)},
            )

        headers = _validate_headers(config.get("headers", {}))
        data = _encode_body(config, headers)
        request = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method=method,
        )
        response = self._open(request, timeout, allow_private, raise_for_status)
        return _handle_response(
            response,
            method=method,
            url=url,
            mode=response_mode,
            raise_for_status=raise_for_status,
            max_bytes=max_bytes,
        )

    def _validate_timeout(self, value: object) -> float:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) <= 0
            or float(value) > self._max_timeout
        ):
            raise NodeConfigError(
                f"timeout must be a positive number <= {self._max_timeout}",
                details={"field": "timeout", "value": repr(value)},
            )
        return float(value)

    def _open(
        self,
        request: urllib.request.Request,
        timeout: float,
        allow_private: bool,
        raise_for_status: bool,
    ) -> HttpResponse:
        try:
            if self._transport is not None:
                response = self._transport(request, timeout)
            else:
                opener = self._opener
                if opener is None:
                    opener = urllib.request.build_opener(
                        _SafeRedirectHandler(allow_private=allow_private)
                    )
                response = opener.open(request, timeout=timeout)
            _response_status(response)
            return response
        except HttpStatusError:
            raise
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw_headers = getattr(exc, "headers", {}) or {}
            headers = _normalize_response_headers(raw_headers)
            try:
                payload = exc.read(4097) if hasattr(exc, "read") else b""
            except Exception:
                payload = b""
            body = _decode_body(bytes(payload)[:4096], headers)
            if not raise_for_status:
                return _BufferedResponse(
                    status=status,
                    headers=headers,
                    payload=body.encode("utf-8"),
                )
            raise HttpStatusError(
                method=request.get_method(),
                url=request.full_url,
                status=status,
                body=body,
                response_headers=headers,
            ) from None
        except HttpClientError:
            raise
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            OSError,
        ) as exc:
            reason = _network_reason(exc)
            raise HttpNetworkError(
                f"HTTP {request.get_method()} request failed: {reason}",
                method=request.get_method(),
                url=request.full_url,
                reason=reason,
            ) from None


class _BufferedResponse:
    """Small response wrapper used when a non-2xx error is intentionally returned."""

    def __init__(
        self,
        *,
        status: int,
        headers: Mapping[str, str],
        payload: bytes,
    ) -> None:
        self.status = status
        self.headers = dict(headers)
        self._payload = payload

    def read(self, amt: int | None = None) -> bytes:
        return self._payload if amt is None else self._payload[:amt]

    def close(self) -> None:
        return None


def _network_reason(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, urllib.error.URLError):
        nested = exc.reason
        if isinstance(nested, (TimeoutError, socket.timeout)):
            return "timeout"
        return f"url_error:{type(nested).__name__}"
    return f"network_error:{type(exc).__name__}"


def _handle_response(
    response: HttpResponse,
    *,
    method: str,
    url: str,
    mode: str,
    raise_for_status: bool,
    max_bytes: int,
) -> dict[str, Any]:
    try:
        status = _response_status(response)
        raw_headers = getattr(response, "headers", {}) or {}
        headers = _normalize_response_headers(raw_headers)
        try:
            payload = response.read(max_bytes + 1)
        except Exception as exc:
            raise HttpNetworkError(
                "Failed while reading HTTP response body",
                method=method,
                url=url,
                reason=f"read_error:{type(exc).__name__}",
            ) from None
        if not isinstance(payload, (bytes, bytearray)):
            payload = bytes(payload)
        if len(payload) > max_bytes:
            raise NodeExecutionError(
                f"HTTP response exceeded {max_bytes} bytes",
                details={"max_response_bytes": max_bytes, "status": status},
            )
        body_text = _decode_body(bytes(payload), headers)
        if not 200 <= status < 300:
            if raise_for_status:
                raise HttpStatusError(
                    method=method,
                    url=url,
                    status=status,
                    body=body_text[:4096],
                    response_headers=headers,
                )
            return {
                "ok": False,
                "status": status,
                "headers": sanitize_headers(headers),
                "body": body_text[:4096],
                "content_type": headers.get("content-type", ""),
            }
        parsed = _parse_response_body(body_text, headers, mode)
        return {
            "ok": True,
            "status": status,
            "headers": sanitize_headers(headers),
            "body": parsed,
            "content_type": headers.get("content-type", ""),
        }
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def _response_status(response: HttpResponse) -> int:
    status = getattr(response, "status", None)
    if status is None:
        status = getattr(response, "code", None)
    if status is None and callable(getattr(response, "getcode", None)):
        status = response.getcode()
    if isinstance(status, bool) or not isinstance(status, int):
        raise HttpNetworkError(
            "HTTP response did not provide an integer status code",
            method="UNKNOWN",
            url="",
            reason="invalid_response_status",
        )
    return status


def _normalize_response_headers(headers: Any) -> dict[str, str]:
    if isinstance(headers, Mapping):
        items = headers.items()
    elif callable(getattr(headers, "items", None)):
        items = headers.items()
    else:
        return {}
    return {str(key).lower(): str(value) for key, value in items}


def _decode_body(payload: bytes, headers: Mapping[str, str]) -> str:
    content_type = headers.get("content-type", "")
    charset = "utf-8"
    match = re.search(r"charset=([A-Za-z0-9._-]+)", content_type, re.IGNORECASE)
    if match:
        charset = match.group(1)
    try:
        return payload.decode(charset)
    except (LookupError, UnicodeDecodeError):
        return payload.decode("utf-8", errors="replace")


def _parse_response_body(body: str, headers: Mapping[str, str], mode: str) -> Any:
    if mode == "text":
        return body
    content_type = headers.get("content-type", "").lower()
    if mode == "auto" and "json" not in content_type:
        return body
    if mode == "json" and not body.strip():
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        if mode == "auto":
            return body
        raise NodeExecutionError(
            "HTTP response body is not valid JSON",
            details={"reason": exc.msg, "line": exc.lineno, "column": exc.colno},
        ) from None


def _validate_headers(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise NodeConfigError(
            "headers must be an object of string values",
            details={"field": "headers", "value_type": type(value).__name__},
        )
    headers: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or _HEADER_NAME.fullmatch(key) is None:
            raise NodeConfigError(
                "HTTP header name is invalid",
                details={"field": "headers", "header": repr(key)},
            )
        if not isinstance(item, str) or "\r" in item or "\n" in item:
            raise NodeConfigError(
                "HTTP header value must be a single-line string",
                details={"field": "headers", "header": key},
            )
        headers[key] = item
    return headers


def _encode_body(config: Mapping[str, Any], headers: dict[str, str]) -> bytes | None:
    if "json_body" in config:
        value = config["json_body"]
        if not any(key.lower() == "content-type" for key in headers):
            headers["Content-Type"] = "application/json"
        return json.dumps(value, ensure_ascii=False).encode("utf-8")
    if "body" not in config or config["body"] is None:
        return None
    value = config["body"]
    if isinstance(value, str):
        return value.encode("utf-8")
    if isinstance(value, (Mapping, list, tuple, int, float, bool)):
        if not any(key.lower() == "content-type" for key in headers):
            headers["Content-Type"] = "application/json"
        return json.dumps(value, ensure_ascii=False).encode("utf-8")
    raise NodeConfigError(
        "HTTP body must be text or a JSON-compatible value",
        details={"field": "body", "value_type": type(value).__name__},
    )


def validate_http_url(
    url: str,
    *,
    allow_private: bool,
    resolve_dns: bool,
) -> urllib.parse.SplitResult:
    """Validate an HTTP(S) URL and reject private/local targets by default."""

    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeUrlError(
            "Malformed HTTP URL",
            details={"url": redact_url(url), "reason": str(exc)},
        ) from None
    if parts.scheme.lower() not in {"http", "https"}:
        raise UnsafeUrlError(
            "Only http and https URLs are allowed",
            details={"url": redact_url(url), "scheme": parts.scheme},
        )
    if parts.username is not None or parts.password is not None:
        raise UnsafeUrlError(
            "Credentials embedded in URLs are not allowed",
            details={"url": redact_url(url)},
        )
    host = parts.hostname
    if not host:
        raise UnsafeUrlError(
            "HTTP URL must include a hostname",
            details={"url": redact_url(url)},
        )
    if allow_private:
        return parts
    normalized_host = host.rstrip(".").lower()
    if normalized_host == "localhost" or normalized_host.endswith(_LOCAL_SUFFIXES):
        raise UnsafeUrlError(
            "HTTP target resolves to a local or private host",
            details={"url": redact_url(url), "host": host, "reason": "local_hostname"},
        )
    literal = _parse_ip(normalized_host)
    if literal is not None:
        if _blocked_ip(literal):
            raise UnsafeUrlError(
                "HTTP target resolves to a private or local address",
                details={
                    "url": redact_url(url),
                    "host": host,
                    "reason": "private_address",
                },
            )
        return parts
    if "." not in normalized_host:
        raise UnsafeUrlError(
            "Single-label HTTP hosts are denied by default",
            details={"url": redact_url(url), "host": host, "reason": "local_hostname"},
        )
    if resolve_dns:
        try:
            addresses = socket.getaddrinfo(
                normalized_host,
                port or (443 if parts.scheme.lower() == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        except OSError:
            raise UnsafeUrlError(
                "HTTP hostname could not be resolved for SSRF validation",
                details={"url": redact_url(url), "host": host, "reason": "dns_error"},
            ) from None
        resolved_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for entry in addresses:
            address = entry[4][0]
            parsed_ip = _parse_ip(str(address))
            if parsed_ip is not None:
                resolved_ips.append(parsed_ip)
        if not resolved_ips:
            raise UnsafeUrlError(
                "HTTP hostname resolved to no usable address",
                details={"url": redact_url(url), "host": host, "reason": "no_address"},
            )
        if any(_blocked_ip(address) for address in resolved_ips):
            raise UnsafeUrlError(
                "HTTP target resolves to a private or local address",
                details={
                    "url": redact_url(url),
                    "host": host,
                    "reason": "private_address",
                },
            )
    return parts


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _blocked_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def http_request(context: ExecutionContext) -> dict[str, Any]:
    """Default HTTP handler using a standard-library opener."""

    return HttpRequestNode()(context)


def register_handlers(
    registry: Any,
    *,
    opener: Any = None,
    transport: Transport | None = None,
    allow_private: bool = False,
) -> None:
    registry.register_kind(
        "action",
        "http_request",
        HttpRequestNode(
            opener=opener,
            transport=transport,
            allow_private=allow_private,
        ),
    )
