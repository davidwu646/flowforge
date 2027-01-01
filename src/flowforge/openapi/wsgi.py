"""Standard-library WSGI app serving OpenAPI JSON, HTML docs, and health."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import secrets
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any
from urllib.parse import unquote

from .builder import OpenApiBuilder
from .models import HTTP_METHODS_ORDER, _copy_json

LOGGER = logging.getLogger(__name__)

JSON_CONTENT_TYPE = "application/json; charset=utf-8"
HTML_CONTENT_TYPE = "text/html; charset=utf-8"
OPENAPI_PATH = "/openapi.json"
DOCS_PATH = "/docs"
HEALTH_PATH = "/health"
OPENAPI_CACHE_CONTROL = "public, max-age=300"
DOCS_CACHE_CONTROL = "public, max-age=300"
HEALTH_CACHE_CONTROL = "no-store"
_OWNED_PATHS = frozenset({OPENAPI_PATH, DOCS_PATH, HEALTH_PATH})

StartResponse = Callable[[str, list[tuple[str, str]], Any], Callable[[bytes], Any]]


@dataclass(frozen=True, slots=True)
class _Response:
    status_code: int
    body: bytes = b""
    content_type: str | None = None
    headers: tuple[tuple[str, str], ...] = ()
    etag: str | None = None
    cache_control: str = HEALTH_CACHE_CONTROL


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _error_body(code: str, message: str) -> bytes:
    return _json_bytes({"error": {"code": code, "message": message}})


def _make_etag(body: bytes) -> str:
    return f'"{hashlib.sha256(body).hexdigest()[:32]}"'


def _etag_matches(header: object, etag: str) -> bool:
    if header is None:
        return False
    text = str(header)
    for raw_token in text.split(","):
        token = raw_token.strip()
        if not token:
            continue
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token == etag or token.strip('"') == etag.strip('"'):
            return True
    return False


def _escape(value: object) -> str:
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _schema_label(schema: object) -> str:
    if not isinstance(schema, Mapping):
        return "schema"
    if "$ref" in schema:
        return str(schema["$ref"])
    if "type" in schema:
        raw_type = schema["type"]
        if isinstance(raw_type, (list, tuple)):
            return " | ".join(str(item) for item in raw_type)
        return str(raw_type)
    for keyword in ("anyOf", "oneOf", "allOf"):
        if keyword in schema:
            return keyword
    return "schema"


def _response_sort_key(status: object) -> tuple[int, int, str]:
    text = str(status)
    if text == "default":
        return (1, 0, text)
    if text.isdigit():
        return (0, int(text), text)
    return (2, 0, text)


def _render_parameters(parameters: object) -> str:
    if not isinstance(parameters, Sequence) or isinstance(parameters, (str, bytes, bytearray)):
        return ""
    rows: list[str] = []
    for parameter in parameters:
        if not isinstance(parameter, Mapping):
            continue
        name = _escape(parameter.get("name", ""))
        location = _escape(parameter.get("in", ""))
        required = "yes" if parameter.get("required") is True else "no"
        schema = _escape(_schema_label(parameter.get("schema")))
        rows.append(
            "<tr>"
            f"<td><code>{name}</code></td>"
            f"<td>{location}</td>"
            f"<td>{required}</td>"
            f"<td><code>{schema}</code></td>"
            "</tr>"
        )
    if not rows:
        return ""
    return (
        "<h4>Parameters</h4>"
        "<table><thead><tr><th>Name</th><th>In</th><th>Required</th><th>Schema</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _render_request_body(request_body: object) -> str:
    if not isinstance(request_body, Mapping):
        return ""
    content = request_body.get("content")
    media_types = (
        ", ".join(_escape(key) for key in sorted(content))
        if isinstance(content, Mapping)
        else ""
    )
    required = "yes" if request_body.get("required") is True else "no"
    description = _escape(request_body.get("description", ""))
    parts = [f"<p><strong>Request body required:</strong> {required}</p>"]
    if media_types:
        parts.append(f"<p><strong>Media types:</strong> {media_types}</p>")
    if description:
        parts.append(f"<p>{description}</p>")
    return f"<section><h4>Request Body</h4>{''.join(parts)}</section>"


def _render_responses(responses: object) -> str:
    if not isinstance(responses, Mapping) or not responses:
        return ""
    rows: list[str] = []
    for status in sorted(responses, key=_response_sort_key):
        response = responses[status]
        if not isinstance(response, Mapping):
            continue
        description = _escape(response.get("description", ""))
        content = response.get("content")
        media_types = (
            ", ".join(_escape(key) for key in sorted(content))
            if isinstance(content, Mapping)
            else ""
        )
        rows.append(
            "<tr>"
            f"<td><code>{_escape(status)}</code></td>"
            f"<td>{description}</td>"
            f"<td>{media_types}</td>"
            "</tr>"
        )
    if not rows:
        return ""
    return (
        "<h4>Responses</h4>"
        "<table><thead><tr><th>Status</th><th>Description</th><th>Content</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _render_security(security: object) -> str:
    if not isinstance(security, Sequence) or isinstance(security, (str, bytes, bytearray)):
        return ""
    labels: list[str] = []
    for requirement in security:
        if not isinstance(requirement, Mapping):
            continue
        for name, scopes in requirement.items():
            if isinstance(scopes, (list, tuple)) and scopes:
                rendered = ", ".join(_escape(scope) for scope in scopes)
                labels.append(f"{_escape(name)} ({rendered})")
            else:
                labels.append(_escape(name))
    if not labels:
        return ""
    return f"<p><strong>Security:</strong> {', '.join(labels)}</p>"


def _render_docs_html(document: Mapping[str, Any], nonce: str) -> bytes:
    info = document.get("info") if isinstance(document.get("info"), Mapping) else {}
    title = info.get("title") or "API Documentation"
    version = info.get("version") or ""
    description = info.get("description") or ""
    paths = document.get("paths") if isinstance(document.get("paths"), Mapping) else {}
    operations: list[tuple[str, str, Mapping[str, Any]]] = []
    for raw_path in sorted(paths, key=lambda item: str(item)):
        path_item = paths[raw_path]
        if not isinstance(path_item, Mapping):
            continue
        for method in HTTP_METHODS_ORDER:
            operation = path_item.get(method)
            if isinstance(operation, Mapping):
                operations.append((method, str(raw_path), operation))

    servers_html = ""
    servers = document.get("servers")
    if isinstance(servers, Sequence) and not isinstance(servers, (str, bytes, bytearray)) and servers:
        server_items: list[str] = []
        for server in servers:
            if not isinstance(server, Mapping):
                continue
            url = _escape(server.get("url", ""))
            server_description = _escape(server.get("description", ""))
            suffix = f" — {server_description}" if server_description else ""
            server_items.append(f"<li><code>{url}</code>{suffix}</li>")
        if server_items:
            servers_html = (
                "<section><h2>Servers</h2><ul>"
                f"{''.join(server_items)}</ul></section>"
            )

    tags_html = ""
    tags = document.get("tags")
    if isinstance(tags, Sequence) and not isinstance(tags, (str, bytes, bytearray)) and tags:
        tag_items: list[str] = []
        for tag in tags:
            if not isinstance(tag, Mapping):
                continue
            name = _escape(tag.get("name", ""))
            tag_description = _escape(tag.get("description", ""))
            suffix = f" — {tag_description}" if tag_description else ""
            tag_items.append(f"<li><strong>{name}</strong>{suffix}</li>")
        if tag_items:
            tags_html = (
                "<section><h2>Tags</h2><ul>"
                f"{''.join(tag_items)}</ul></section>"
            )

    operation_sections: list[str] = []
    for method, path, operation in operations:
        summary = operation.get("summary") or operation.get("operationId") or f"{method.upper()} {path}"
        operation_id = operation.get("operationId")
        operation_description = operation.get("description")
        tags_value = operation.get("tags")
        tags_line = ""
        if isinstance(tags_value, Sequence) and not isinstance(tags_value, (str, bytes, bytearray)) and tags_value:
            tags_line = (
                "<p><strong>Tags:</strong> "
                + ", ".join(_escape(tag) for tag in tags_value)
                + "</p>"
            )
        operation_id_line = (
            f"<p><strong>Operation ID:</strong> <code>{_escape(operation_id)}</code></p>"
            if operation_id
            else ""
        )
        description_line = (
            f"<p class=\"operation-description\">{_escape(operation_description)}</p>"
            if operation_description
            else ""
        )
        method_class = method if method in HTTP_METHODS_ORDER else "other"
        operation_sections.append(
            "<article class=\"operation\">"
            "<div class=\"operation-line\">"
            f"<span class=\"method method-{method_class}\">{_escape(method.upper())}</span>"
            f"<code class=\"path\">{_escape(path)}</code>"
            "</div>"
            f"<h3>{_escape(summary)}</h3>"
            f"{operation_id_line}{tags_line}{description_line}"
            f"{_render_parameters(operation.get('parameters'))}"
            f"{_render_request_body(operation.get('requestBody'))}"
            f"{_render_responses(operation.get('responses'))}"
            f"{_render_security(operation.get('security'))}"
            "</article>"
        )
    operations_html = (
        "".join(operation_sections)
        if operation_sections
        else '<p class="empty">No operations documented.</p>'
    )
    header_meta = " · ".join(
        part for part in (_escape(version), _escape(document.get("openapi", ""))) if part
    )
    description_html = (
        f"<p class=\"api-description\">{_escape(description)}</p>"
        if description
        else ""
    )
    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="referrer" content="no-referrer">
  <meta name="color-scheme" content="light">
  <title>{_escape(title)} — API Documentation</title>
  <style nonce="{_escape(nonce)}">
    :root {{ color-scheme: light; font-family: system-ui, -apple-system, sans-serif; }}
    body {{ margin: 0; padding: 2rem; color: #1f2937; background: #f8fafc; line-height: 1.5; }}
    main, header {{ max-width: 980px; margin: 0 auto; }}
    h1 {{ margin-bottom: 0.25rem; }}
    h2 {{ margin-top: 2rem; border-bottom: 1px solid #cbd5e1; padding-bottom: 0.25rem; }}
    .meta, .api-description, .operation-description {{ color: #475569; }}
    .operation {{ background: #fff; border: 1px solid #cbd5e1; border-radius: 0.5rem; padding: 1rem 1.25rem; margin: 1rem 0; }}
    .operation-line {{ display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }}
    .method {{ display: inline-block; min-width: 4.5rem; text-align: center; border-radius: 0.25rem; padding: 0.15rem 0.45rem; font-weight: 700; font-size: 0.8rem; color: #fff; background: #475569; }}
    .method-get {{ background: #0369a1; }} .method-post {{ background: #15803d; }}
    .method-put {{ background: #b45309; }} .method-patch {{ background: #7c3aed; }}
    .method-delete {{ background: #b91c1c; }}
    code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
    .path {{ font-weight: 600; }}
    table {{ border-collapse: collapse; width: 100%; margin: 0.5rem 0 1rem; font-size: 0.92rem; }}
    th, td {{ border: 1px solid #cbd5e1; padding: 0.4rem 0.55rem; text-align: left; vertical-align: top; }}
    th {{ background: #f1f5f9; }}
    ul {{ padding-left: 1.25rem; }}
  </style>
</head>
<body>
  <header>
    <h1>{_escape(title)}</h1>
    <p class="meta">{header_meta}</p>
    {description_html}
  </header>
  <main>
    {servers_html}
    {tags_html}
    <section id="operations">
      <h2>Operations</h2>
      {operations_html}
    </section>
  </main>
</body>
</html>
"""
    return page.encode("utf-8")


@dataclass(frozen=True, slots=True)
class OpenApiWSGIApp:
    """Thread-safe WSGI callable serving OpenAPI JSON and HTML documentation."""

    document: Mapping[str, Any] | OpenApiBuilder
    application: Callable[..., Any] | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    _json_body: bytes = field(init=False, repr=False, compare=False)
    _openapi_etag: str = field(init=False, repr=False, compare=False)
    _docs_body: bytes = field(init=False, repr=False, compare=False)
    _docs_etag: str = field(init=False, repr=False, compare=False)
    _health_body: bytes = field(init=False, repr=False, compare=False)
    _csp: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.application is not None and not callable(self.application):
            raise TypeError("application must be callable or None")
        source = self.document.build() if isinstance(self.document, OpenApiBuilder) else self.document
        if not isinstance(source, Mapping):
            raise TypeError("document must be an OpenApiBuilder or mapping")
        copied = _copy_json(dict(source), path="$")
        nonce = secrets.token_urlsafe(18)
        csp = (
            "default-src 'none'; "
            f"style-src 'nonce-{nonce}'; "
            "script-src 'none'; img-src 'none'; font-src 'none'; "
            "connect-src 'none'; object-src 'none'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'"
        )
        json_body = _json_bytes(copied)
        docs_body = _render_docs_html(copied, nonce)
        info = copied.get("info") if isinstance(copied.get("info"), Mapping) else {}
        version = info.get("version", "0.9.0")
        health_body = _json_bytes(
            {"status": "ok", "service": "flowforge", "version": str(version)}
        )
        object.__setattr__(self, "document", copied)
        object.__setattr__(self, "_json_body", json_body)
        object.__setattr__(self, "_openapi_etag", _make_etag(json_body))
        object.__setattr__(self, "_docs_body", docs_body)
        object.__setattr__(self, "_docs_etag", _make_etag(docs_body))
        object.__setattr__(self, "_health_body", health_body)
        object.__setattr__(self, "_csp", csp)

    def __call__(self, environ: dict[str, Any], start_response: StartResponse) -> Iterable[bytes]:
        method = str(environ.get("REQUEST_METHOD", "GET") or "GET").upper()
        raw_path = unquote(str(environ.get("PATH_INFO", "/") or "/"))
        path = raw_path.rstrip("/") or "/"
        if path not in _OWNED_PATHS:
            if self.application is not None:
                return self.application(environ, start_response)
            response = _Response(
                status_code=404,
                body=_error_body("NOT_FOUND", "Not found"),
                content_type=JSON_CONTENT_TYPE,
            )
            return self._send(start_response, response, head=method == "HEAD")
        try:
            response = self._dispatch(environ, path, method)
        except Exception:
            LOGGER.exception("Unhandled error while serving OpenAPI docs")
            response = _Response(
                status_code=500,
                body=_error_body("INTERNAL_ERROR", "Internal server error"),
                content_type=JSON_CONTENT_TYPE,
            )
        return self._send(start_response, response, head=method == "HEAD")

    def _dispatch(
        self, environ: dict[str, Any], path: str, method: str
    ) -> _Response:
        if method not in {"GET", "HEAD"}:
            return _Response(
                status_code=405,
                body=_error_body("METHOD_NOT_ALLOWED", "Method not allowed"),
                content_type=JSON_CONTENT_TYPE,
                headers=(("Allow", "GET, HEAD"),),
                cache_control="no-store",
            )
        if path == OPENAPI_PATH:
            if _etag_matches(environ.get("HTTP_IF_NONE_MATCH"), self._openapi_etag):
                return _Response(
                    status_code=304,
                    etag=self._openapi_etag,
                    cache_control=OPENAPI_CACHE_CONTROL,
                )
            return _Response(
                status_code=200,
                body=self._json_body,
                content_type=JSON_CONTENT_TYPE,
                etag=self._openapi_etag,
                cache_control=OPENAPI_CACHE_CONTROL,
            )
        if path == DOCS_PATH:
            if _etag_matches(environ.get("HTTP_IF_NONE_MATCH"), self._docs_etag):
                return _Response(
                    status_code=304,
                    etag=self._docs_etag,
                    cache_control=DOCS_CACHE_CONTROL,
                )
            return _Response(
                status_code=200,
                body=self._docs_body,
                content_type=HTML_CONTENT_TYPE,
                etag=self._docs_etag,
                cache_control=DOCS_CACHE_CONTROL,
            )
        return _Response(
            status_code=200,
            body=self._health_body,
            content_type=JSON_CONTENT_TYPE,
            cache_control=HEALTH_CACHE_CONTROL,
        )

    def _send(
        self,
        start_response: StartResponse,
        response: _Response,
        *,
        head: bool,
    ) -> list[bytes]:
        try:
            phrase = HTTPStatus(response.status_code).phrase
        except ValueError:
            phrase = "Response"
        headers: list[tuple[str, str]] = [
            ("Content-Security-Policy", self._csp),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "no-referrer"),
            ("Cross-Origin-Opener-Policy", "same-origin"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
            ("Permissions-Policy", "camera=(), geolocation=(), microphone=()"),
            ("Cache-Control", response.cache_control),
        ]
        if response.etag is not None:
            headers.append(("ETag", response.etag))
        if response.content_type is not None:
            headers.append(("Content-Type", response.content_type))
        headers.append(("Content-Length", str(len(response.body))))
        headers.extend(response.headers)
        start_response(f"{response.status_code} {phrase}", headers)
        if head or response.status_code == 304 or not response.body:
            return []
        return [response.body]


def make_openapi_app(
    document: Mapping[str, Any] | OpenApiBuilder | None = None,
    *,
    builder: OpenApiBuilder | None = None,
    application: Callable[..., Any] | None = None,
) -> OpenApiWSGIApp:
    """Create a standalone or mounted OpenAPI docs WSGI application."""

    if document is None:
        document = builder
    elif builder is not None:
        raise TypeError("provide either document or builder, not both")
    if document is None:
        raise TypeError("document or builder is required")
    return OpenApiWSGIApp(document=document, application=application)


create_openapi_app = make_openapi_app
make_openapi_wsgi_app = make_openapi_app
OpenApiDocsApp = OpenApiWSGIApp


def mount_openapi(
    application: Callable[..., Any],
    document: Mapping[str, Any] | OpenApiBuilder,
) -> OpenApiWSGIApp:
    """Mount OpenAPI docs routes in front of an existing WSGI application."""

    if not callable(application):
        if callable(document):
            application, document = document, application
        else:
            raise TypeError("application must be callable")
    return OpenApiWSGIApp(document=document, application=application)


__all__ = [
    "DOCS_CACHE_CONTROL",
    "DOCS_PATH",
    "HEALTH_CACHE_CONTROL",
    "HEALTH_PATH",
    "HTML_CONTENT_TYPE",
    "JSON_CONTENT_TYPE",
    "OPENAPI_CACHE_CONTROL",
    "OPENAPI_PATH",
    "OpenApiDocsApp",
    "OpenApiWSGIApp",
    "StartResponse",
    "create_openapi_app",
    "make_openapi_app",
    "make_openapi_wsgi_app",
    "mount_openapi",
]
