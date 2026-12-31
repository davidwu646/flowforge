"""Small stdlib-only WSGI application for the editor document API."""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from datetime import datetime
from http import HTTPStatus
from typing import Any, Callable
from urllib.parse import parse_qs, unquote

from .errors import BadRequest, EditorApiError, NotFound
from .service import EditorService, _coerce_document


JSON_CONTENT_TYPE = "application/json; charset=utf-8"


def _json_default(value: object) -> Any:
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return value.to_dict()
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


def _jsonable(value: object) -> Any:
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return _jsonable(to_dict())
    if is_dataclass(value):
        return _jsonable(asdict(value))
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _document_dict(document: object) -> dict[str, Any]:
    if isinstance(document, dict):
        return document
    to_dict = getattr(document, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
        if isinstance(result, dict):
            return result
    return _coerce_document(document).to_dict()


def _version_of(value: object) -> int | None:
    if isinstance(value, dict):
        version = value.get("version")
        if isinstance(version, int) and not isinstance(version, bool):
            return version
        for key in ("document", "flowforge"):
            nested = value.get(key)
            if isinstance(nested, dict):
                found = _version_of(nested)
                if found is not None:
                    return found
        return None
    version = getattr(value, "version", None)
    if isinstance(version, int) and not isinstance(version, bool):
        return version
    return None


def _status_line(status: int) -> str:
    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:
        phrase = "Unknown"
    return f"{status} {phrase}"


def _parse_if_match(environ: dict[str, Any]) -> int | None:
    raw = environ.get("HTTP_IF_MATCH")
    if raw is None:
        return None
    text = str(raw).strip()
    if "," in text:
        text = text.split(",", 1)[0].strip()
    if text.startswith("W/"):
        text = text[2:].strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    if not text or text == "*":
        return None
    try:
        version = int(text)
    except ValueError as exc:
        raise BadRequest("If-Match must contain an integer document version") from exc
    if version < 0:
        raise BadRequest("If-Match version must be non-negative")
    return version


def _parse_query(environ: dict[str, Any]) -> dict[str, str]:
    parsed = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
    return {key: values[-1] for key, values in parsed.items() if values}


def _read_json(environ: dict[str, Any], *, allow_empty: bool) -> Any:
    stream = environ.get("wsgi.input")
    content_length = environ.get("CONTENT_LENGTH")
    raw = b""
    if stream is not None:
        if content_length not in (None, ""):
            try:
                length = int(content_length)
            except (TypeError, ValueError) as exc:
                raise BadRequest("CONTENT_LENGTH must be an integer") from exc
            if length < 0:
                raise BadRequest("CONTENT_LENGTH must be non-negative")
            raw = stream.read(length)
        else:
            raw = stream.read()
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if not raw:
        if allow_empty:
            return {}
        raise BadRequest("request body must not be empty")
    try:
        return json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise BadRequest("request body must be valid UTF-8") from exc
    except json.JSONDecodeError as exc:
        raise BadRequest(f"request body is not valid JSON: {exc.msg}") from exc


class EditorWsgiApp:
    def __init__(self, service: EditorService):
        self.service = service

    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]):
        try:
            status, headers, payload = self._dispatch(environ)
        except EditorApiError as exc:
            status = exc.status_code
            headers = []
            payload = {"error": exc.to_dict()}
        except Exception:
            status = 500
            headers = []
            payload = {
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "internal server error",
                }
            }

        body = json.dumps(
            _jsonable(payload),
            ensure_ascii=False,
            separators=(",", ":"),
            default=_json_default,
        ).encode("utf-8")
        final_headers = list(headers)
        if not any(name.lower() == "content-type" for name, _ in final_headers):
            final_headers.append(("Content-Type", JSON_CONTENT_TYPE))
        if not any(name.lower() == "content-length" for name, _ in final_headers):
            final_headers.append(("Content-Length", str(len(body))))
        start_response(_status_line(status), final_headers)
        return [body]

    def _dispatch(self, environ: dict[str, Any]) -> tuple[int, list[tuple[str, str]], Any]:
        method = str(environ.get("REQUEST_METHOD", "GET")).upper()
        path = str(environ.get("PATH_INFO", "") or "/")
        if not path.startswith("/"):
            path = "/" + path
        raw_parts = [part for part in path.split("/") if part]
        query = _parse_query(environ)

        if raw_parts == ["editor", "documents"]:
            if method == "GET":
                return self._list_documents(query)
            if method == "POST":
                body = _read_json(environ, allow_empty=False)
                created = self.service.create_document(body)
                return 201, self._etag_headers(created), _document_dict(created)
            return self._method_not_allowed("GET, POST")

        if raw_parts == ["editor", "import"]:
            if method != "POST":
                return self._method_not_allowed("POST")
            body = _read_json(environ, allow_empty=False)
            format_name = query.get("format")
            if isinstance(body, dict) and "data" in body and isinstance(body["data"], dict):
                payload = body["data"]
                if format_name is None:
                    format_name = body.get("format")
            else:
                payload = body
            result = self.service.import_document(payload, format_name)
            document = getattr(result, "document", result)
            response = {
                "document": _document_dict(document),
                "warnings": list(getattr(result, "warnings", ())),
                "stripped_fields": list(getattr(result, "stripped_fields", ())),
                "version": document.version,
            }
            return 200, self._etag_headers(document), response

        if len(raw_parts) == 3 and raw_parts[:2] == ["editor", "documents"]:
            document_id = unquote(raw_parts[2])
            if method == "GET":
                document = self.service.get(document_id)
                return 200, self._etag_headers(document), _document_dict(document)
            if method == "PUT":
                expected = _parse_if_match(environ)
                body = _read_json(environ, allow_empty=False)
                document = self.service.update(document_id, body, expected)
                return 200, self._etag_headers(document), _document_dict(document)
            if method == "DELETE":
                expected = _parse_if_match(environ)
                document = self.service.delete(document_id, expected)
                payload = dict(_document_dict(document))
                payload["deleted"] = True
                return 200, self._etag_headers(document), payload
            return self._method_not_allowed("GET, PUT, DELETE")

        if len(raw_parts) == 4 and raw_parts[:2] == ["editor", "documents"]:
            document_id = unquote(raw_parts[2])
            action = raw_parts[3]
            if action == "export":
                if method != "GET":
                    return self._method_not_allowed("GET")
                payload = self.service.export_document(document_id, query.get("format", "native"))
                version = _version_of(payload)
                headers = [("ETag", str(version))] if version is not None else []
                return 200, headers, payload
            if action not in {"operations", "undo", "redo", "layout", "compile", "lint", "duplicate"}:
                raise _route_not_found(path)
            if method != "POST":
                return self._method_not_allowed("POST")
            return self._handle_action(environ, document_id, action)

        raise _route_not_found(path)

    def _handle_action(
        self,
        environ: dict[str, Any],
        document_id: str,
        action: str,
    ) -> tuple[int, list[tuple[str, str]], Any]:
        if action == "operations":
            expected = _parse_if_match(environ)
            body = _read_json(environ, allow_empty=False)
            document = self.service.apply_operations(document_id, body, expected)
            return 200, self._etag_headers(document), _document_dict(document)
        if action == "undo":
            expected = _parse_if_match(environ)
            _read_json(environ, allow_empty=True)
            document = self.service.undo(document_id, expected)
            return 200, self._etag_headers(document), _document_dict(document)
        if action == "redo":
            expected = _parse_if_match(environ)
            _read_json(environ, allow_empty=True)
            document = self.service.redo(document_id, expected)
            return 200, self._etag_headers(document), _document_dict(document)
        if action == "layout":
            expected = _parse_if_match(environ)
            body = _read_json(environ, allow_empty=True)
            document = self.service.layout(document_id, body, expected)
            return 200, self._etag_headers(document), _document_dict(document)
        if action == "compile":
            _read_json(environ, allow_empty=True)
            summary = self.service.compile(document_id)
            return 200, self._compile_etag(summary), _jsonable(summary)
        if action == "lint":
            _read_json(environ, allow_empty=True)
            diagnostics = self.service.lint(document_id)
            document = self.service.get(document_id)
            ok = not any(
                isinstance(item, dict) and item.get("severity") == "error"
                for item in diagnostics
            )
            return 200, self._etag_headers(document), {"ok": ok, "diagnostics": diagnostics}
        if action == "duplicate":
            expected = _parse_if_match(environ)
            _read_json(environ, allow_empty=True)
            document = self.service.duplicate(document_id, expected)
            return 201, self._etag_headers(document), _document_dict(document)
        raise NotFound(document_id)

    def _list_documents(
        self,
        query: dict[str, str],
    ) -> tuple[int, list[tuple[str, str]], Any]:
        search = query.get("search")
        limit = self._query_int(query, "limit", 50)
        offset = self._query_int(query, "offset", 0)
        page = self.service.list(search=search, limit=limit, offset=offset)
        to_dict = getattr(page, "to_dict", None)
        if callable(to_dict):
            payload = to_dict(_document_dict)
        elif isinstance(page, dict):
            payload = page
        else:
            payload = {
                "items": [_document_dict(item) for item in getattr(page, "items", page)],
                "total": getattr(page, "total", 0),
                "limit": limit,
                "offset": offset,
                "has_more": getattr(page, "has_more", lambda: False)(),
            }
        return 200, [], payload

    @staticmethod
    def _query_int(query: dict[str, str], name: str, default: int) -> int:
        raw = query.get(name)
        if raw is None or raw == "":
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise BadRequest(f"query parameter {name!r} must be an integer") from exc

    @staticmethod
    def _etag_headers(value: object) -> list[tuple[str, str]]:
        version = _version_of(value)
        if version is None:
            return []
        return [("ETag", str(version))]

    @staticmethod
    def _compile_etag(summary: object) -> list[tuple[str, str]]:
        if isinstance(summary, dict):
            workflow = summary.get("workflow")
            if isinstance(workflow, dict):
                version = workflow.get("document_version")
                if isinstance(version, int) and not isinstance(version, bool):
                    return [("ETag", str(version))]
        return []

    @staticmethod
    def _method_not_allowed(allow: str) -> tuple[int, list[tuple[str, str]], Any]:
        return (
            405,
            [("Allow", allow)],
            {
                "error": {
                    "code": "METHOD_NOT_ALLOWED",
                    "message": "method not allowed",
                    "details": {"allow": allow},
                }
            },
        )


def make_editor_app(service: EditorService) -> EditorWsgiApp:
    """Build a WSGI callable bound to an ``EditorService``."""

    return EditorWsgiApp(service)


def _route_not_found(path: str) -> EditorApiError:
    return EditorApiError(
        f"route not found: {path}",
        code="NOT_FOUND",
        status_code=404,
    )


__all__ = ["make_editor_app"]
