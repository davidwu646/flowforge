"""Tests for the OpenAPI WSGI documentation application."""

from __future__ import annotations

import json
import re
import unittest
from typing import Any

from flowforge.openapi import (
    DOCS_CACHE_CONTROL,
    DOCS_PATH,
    HEALTH_CACHE_CONTROL,
    HEALTH_PATH,
    HTML_CONTENT_TYPE,
    JSON_CONTENT_TYPE,
    OPENAPI_CACHE_CONTROL,
    OPENAPI_PATH,
    OpenApiBuilder,
    OpenApiDocsApp,
    OpenApiWSGIApp,
    create_openapi_app,
    make_openapi_app,
    make_openapi_wsgi_app,
    mount_openapi,
)


def sample_document() -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "FlowForge API",
            "version": "0.9.0",
            "description": "Workflow management API",
        },
        "servers": [
            {"url": "https://api.example.test", "description": "Production"}
        ],
        "tags": [{"name": "users", "description": "User operations"}],
        "paths": {
            "/users": {
                "post": {
                    "operationId": "createUser",
                    "summary": "Create a user",
                    "tags": ["users"],
                    "requestBody": {
                        "required": True,
                        "description": "New user payload",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "responses": {
                        "201": {"description": "User created"},
                        "400": {"description": "Invalid input"},
                    },
                }
            },
            "/users/{id}": {
                "get": {
                    "operationId": "getUser",
                    "summary": "Get a user",
                    "description": "Fetch one user by identifier",
                    "tags": ["users"],
                    "parameters": [
                        {
                            "name": "id",
                            "in": "path",
                            "required": True,
                            "schema": {"$ref": "#/components/schemas/UserId"},
                        },
                        {
                            "name": "verbose",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "boolean"},
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": "User found",
                            "content": {
                                "application/json": {"schema": {"type": "object"}}
                            },
                        },
                        "404": {"description": "User not found"},
                        "default": {"description": "Unexpected error"},
                    },
                    "security": [{"bearerAuth": ["users:read"]}],
                },
                "delete": {
                    "operationId": "deleteUser",
                    "summary": "Delete a user",
                    "responses": {"204": {"description": "User deleted"}},
                },
            },
        },
        "components": {
            "schemas": {"UserId": {"type": "string", "format": "uuid"}},
            "securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}},
        },
    }


def malicious_document() -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {
            "title": '<script>alert("title")</script>',
            "version": "<b>v1</b>",
            "description": '<img src=x onerror=alert("desc")>',
        },
        "servers": [
            {
                "url": "https://<evil>.example",
                "description": "<script>server</script>",
            }
        ],
        "tags": [{"name": "<tag>", "description": "<i>tag description</i>"}],
        "paths": {
            "/items/<img src=x onerror=alert(1)>": {
                "get": {
                    "operationId": "op<script>",
                    "summary": "<svg onload=alert('summary')>",
                    "description": "<script>operation description</script>",
                    "tags": ["<tag>"],
                    "parameters": [
                        {
                            "name": "<param>",
                            "in": "<query>",
                            "required": True,
                            "schema": {"$ref": "<ref>"},
                        },
                        {
                            "name": "typed",
                            "in": "query",
                            "schema": {"type": ["<type>", "null"]},
                        },
                    ],
                    "requestBody": {
                        "required": True,
                        "description": "<script>request body</script>",
                        "content": {"<media>": {}},
                    },
                    "responses": {
                        "<200>": {
                            "description": "<script>response description</script>",
                            "content": {"<response-media>": {}},
                        }
                    },
                    "security": [{"<scheme>": ["<scope>"]}],
                }
            }
        },
    }


def make_environ(
    path: str = OPENAPI_PATH,
    method: str = "GET",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "8000",
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
        "wsgi.input": None,
        "wsgi.errors": None,
        "wsgi.multithread": False,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
    }
    if extra:
        environ.update(extra)
    return environ


def invoke(
    app: Any,
    path: str = OPENAPI_PATH,
    method: str = "GET",
    extra: dict[str, Any] | None = None,
) -> tuple[str, dict[str, str], list[tuple[str, str]], bytes]:
    captured: dict[str, Any] = {}

    def start_response(
        status: str,
        headers: list[tuple[str, str]],
        exc_info: Any = None,
    ) -> None:
        captured["status"] = status
        captured["headers"] = headers
        captured["exc_info"] = exc_info

    environ = make_environ(path, method, extra)
    body = b"".join(app(environ, start_response))
    raw_headers = captured["headers"]
    headers = {key.lower(): value for key, value in raw_headers}
    return captured["status"], headers, raw_headers, body


class JsonEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.document = sample_document()
        self.app = make_openapi_app(self.document)

    def test_openapi_status_and_content_type(self) -> None:
        status, headers, _, _ = invoke(self.app, OPENAPI_PATH)
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["content-type"], JSON_CONTENT_TYPE)

    def test_openapi_body_matches_document(self) -> None:
        _, _, _, body = invoke(self.app, OPENAPI_PATH)
        self.assertEqual(json.loads(body.decode("utf-8")), self.document)

    def test_openapi_body_is_deterministic_compact_json(self) -> None:
        _, _, _, body = invoke(self.app, OPENAPI_PATH)
        expected = json.dumps(
            self.document,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        self.assertEqual(body, expected)

    def test_openapi_etag_is_quoted_hex_digest(self) -> None:
        _, headers, _, _ = invoke(self.app, OPENAPI_PATH)
        self.assertRegex(headers["etag"], r'^"[0-9a-f]{32}"$')

    def test_openapi_etag_is_stable(self) -> None:
        _, first, _, _ = invoke(self.app, OPENAPI_PATH)
        _, second, _, _ = invoke(self.app, OPENAPI_PATH)
        self.assertEqual(first["etag"], second["etag"])

    def test_openapi_cache_control(self) -> None:
        _, headers, _, _ = invoke(self.app, OPENAPI_PATH)
        self.assertEqual(headers["cache-control"], OPENAPI_CACHE_CONTROL)
        self.assertEqual(headers["cache-control"], "public, max-age=300")

    def test_openapi_content_length_matches_body(self) -> None:
        _, headers, _, body = invoke(self.app, OPENAPI_PATH)
        self.assertEqual(headers["content-length"], str(len(body)))

    def test_openapi_security_headers(self) -> None:
        _, headers, _, _ = invoke(self.app, OPENAPI_PATH)
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["x-frame-options"], "DENY")
        self.assertEqual(headers["referrer-policy"], "no-referrer")
        self.assertEqual(headers["cross-origin-opener-policy"], "same-origin")
        self.assertEqual(headers["cross-origin-resource-policy"], "same-origin")
        self.assertIn("camera=()", headers["permissions-policy"])

    def test_openapi_csp_present(self) -> None:
        _, headers, _, _ = invoke(self.app, OPENAPI_PATH)
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertIn("script-src 'none'", headers["content-security-policy"])

    def test_openapi_head_same_headers_and_empty_body(self) -> None:
        _, get_headers, _, get_body = invoke(self.app, OPENAPI_PATH, "GET")
        status, head_headers, _, head_body = invoke(self.app, OPENAPI_PATH, "HEAD")
        self.assertEqual(status, "200 OK")
        self.assertEqual(head_body, b"")
        self.assertEqual(head_headers["content-length"], str(len(get_body)))
        self.assertEqual(head_headers["content-type"], get_headers["content-type"])
        self.assertEqual(head_headers["etag"], get_headers["etag"])

    def test_lowercase_get_method_is_accepted(self) -> None:
        status, _, _, body = invoke(self.app, OPENAPI_PATH, "get")
        self.assertEqual(status, "200 OK")
        self.assertTrue(body)

    def test_trailing_slash_on_openapi_path(self) -> None:
        status, _, _, body = invoke(self.app, "/openapi.json/")
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(body)["openapi"], "3.1.0")

    def test_percent_encoded_openapi_path(self) -> None:
        status, _, _, body = invoke(self.app, "/openapi%2Ejson")
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(body)["info"]["title"], "FlowForge API")

    def test_unknown_path_standalone_returns_json_404(self) -> None:
        status, headers, _, body = invoke(self.app, "/missing")
        self.assertEqual(status, "404 Not Found")
        self.assertEqual(headers["content-type"], JSON_CONTENT_TYPE)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(json.loads(body)["error"]["code"], "NOT_FOUND")

    def test_missing_path_info_defaults_to_root_404(self) -> None:
        environ = make_environ()
        del environ["PATH_INFO"]
        captured: dict[str, Any] = {}

        def start_response(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> None:
            captured["status"] = status

        list(self.app(environ, start_response))
        self.assertEqual(captured["status"], "404 Not Found")

    def test_missing_method_defaults_to_get(self) -> None:
        environ = make_environ()
        del environ["REQUEST_METHOD"]
        captured: dict[str, Any] = {}

        def start_response(status: str, headers: list[tuple[str, str]], exc_info: Any = None) -> None:
            captured["status"] = status

        body = b"".join(self.app(environ, start_response))
        self.assertEqual(captured["status"], "200 OK")
        self.assertTrue(body)

    def test_document_is_copied_at_construction(self) -> None:
        self.document["info"]["title"] = "Mutated"
        _, _, _, body = invoke(self.app, OPENAPI_PATH)
        self.assertEqual(json.loads(body)["info"]["title"], "FlowForge API")

    def test_builder_changes_after_construction_are_not_served(self) -> None:
        builder = OpenApiBuilder("Original", "1.0.0")
        app = make_openapi_app(builder)
        builder.add_tag("late")
        _, _, _, body = invoke(app, OPENAPI_PATH)
        self.assertNotIn("tags", json.loads(body))

    def test_openapi_route_with_post_is_not_routed_as_404(self) -> None:
        status, _, _, _ = invoke(self.app, OPENAPI_PATH, "POST")
        self.assertEqual(status, "405 Method Not Allowed")


class ConditionalRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = make_openapi_app(sample_document())
        _, headers, _, _ = invoke(self.app, OPENAPI_PATH)
        self.etag = headers["etag"]

    def test_exact_etag_returns_304(self) -> None:
        status, headers, _, body = invoke(
            self.app, OPENAPI_PATH, extra={"HTTP_IF_NONE_MATCH": self.etag}
        )
        self.assertEqual(status, "304 Not Modified")
        self.assertEqual(body, b"")
        self.assertEqual(headers["etag"], self.etag)

    def test_weak_etag_returns_304(self) -> None:
        status, _, _, body = invoke(
            self.app,
            OPENAPI_PATH,
            extra={"HTTP_IF_NONE_MATCH": f"W/{self.etag}"},
        )
        self.assertEqual(status, "304 Not Modified")
        self.assertEqual(body, b"")

    def test_comma_separated_etag_list_returns_304(self) -> None:
        status, _, _, _ = invoke(
            self.app,
            OPENAPI_PATH,
            extra={"HTTP_IF_NONE_MATCH": f'"stale", {self.etag}, "other"'},
        )
        self.assertEqual(status, "304 Not Modified")

    def test_wildcard_if_none_match_returns_304(self) -> None:
        status, _, _, _ = invoke(
            self.app, OPENAPI_PATH, extra={"HTTP_IF_NONE_MATCH": "*"}
        )
        self.assertEqual(status, "304 Not Modified")

    def test_unquoted_etag_returns_304(self) -> None:
        status, _, _, _ = invoke(
            self.app,
            OPENAPI_PATH,
            extra={"HTTP_IF_NONE_MATCH": self.etag.strip('"')},
        )
        self.assertEqual(status, "304 Not Modified")

    def test_etag_list_with_whitespace_returns_304(self) -> None:
        status, _, _, _ = invoke(
            self.app,
            OPENAPI_PATH,
            extra={"HTTP_IF_NONE_MATCH": f'  "missing" ,  {self.etag}  '},
        )
        self.assertEqual(status, "304 Not Modified")

    def test_stale_etag_returns_full_200(self) -> None:
        status, headers, _, body = invoke(
            self.app,
            OPENAPI_PATH,
            extra={"HTTP_IF_NONE_MATCH": '"deadbeef"'},
        )
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["content-length"], str(len(body)))
        self.assertGreater(len(body), 0)

    def test_empty_if_none_match_returns_200(self) -> None:
        status, _, _, body = invoke(
            self.app, OPENAPI_PATH, extra={"HTTP_IF_NONE_MATCH": ""}
        )
        self.assertEqual(status, "200 OK")
        self.assertTrue(body)

    def test_304_has_cache_and_security_headers_but_no_content_type(self) -> None:
        _, headers, _, _ = invoke(
            self.app, OPENAPI_PATH, extra={"HTTP_IF_NONE_MATCH": self.etag}
        )
        self.assertEqual(headers["cache-control"], OPENAPI_CACHE_CONTROL)
        self.assertIn("content-security-policy", headers)
        self.assertNotIn("content-type", headers)
        self.assertEqual(headers["content-length"], "0")

    def test_head_conditional_request_returns_304(self) -> None:
        status, _, _, body = invoke(
            self.app,
            OPENAPI_PATH,
            "HEAD",
            extra={"HTTP_IF_NONE_MATCH": self.etag},
        )
        self.assertEqual(status, "304 Not Modified")
        self.assertEqual(body, b"")

    def test_docs_etag_is_used_for_conditional_requests(self) -> None:
        _, docs_headers, _, _ = invoke(self.app, DOCS_PATH)
        status, headers, _, body = invoke(
            self.app,
            DOCS_PATH,
            extra={"HTTP_IF_NONE_MATCH": docs_headers["etag"]},
        )
        self.assertEqual(status, "304 Not Modified")
        self.assertEqual(body, b"")
        self.assertEqual(headers["etag"], docs_headers["etag"])
        self.assertEqual(headers["cache-control"], DOCS_CACHE_CONTROL)

    def test_stale_docs_etag_returns_200(self) -> None:
        status, _, _, body = invoke(
            self.app, DOCS_PATH, extra={"HTTP_IF_NONE_MATCH": '"stale"'}
        )
        self.assertEqual(status, "200 OK")
        self.assertIn(b"<!doctype html>", body)

    def test_health_ignores_if_none_match(self) -> None:
        status, _, _, _ = invoke(
            self.app, HEALTH_PATH, extra={"HTTP_IF_NONE_MATCH": "*"}
        )
        self.assertEqual(status, "200 OK")


class DocsEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = make_openapi_app(sample_document())
        self.status, self.headers, _, self.body = invoke(self.app, DOCS_PATH)
        self.html = self.body.decode("utf-8")

    def test_docs_status_and_content_type(self) -> None:
        self.assertEqual(self.status, "200 OK")
        self.assertEqual(self.headers["content-type"], HTML_CONTENT_TYPE)

    def test_docs_doctype_and_language(self) -> None:
        self.assertTrue(self.html.startswith("<!doctype html>"))
        self.assertIn('<html lang="en">', self.html)

    def test_docs_renders_title_version_and_description(self) -> None:
        self.assertIn("FlowForge API", self.html)
        self.assertIn("0.9.0", self.html)
        self.assertIn("Workflow management API", self.html)

    def test_docs_renders_operation_method_path_and_summary(self) -> None:
        self.assertIn("GET", self.html)
        self.assertIn("POST", self.html)
        self.assertIn("DELETE", self.html)
        self.assertIn("/users/{id}", self.html)
        self.assertIn("Get a user", self.html)
        self.assertIn("Create a user", self.html)

    def test_docs_renders_operation_id_and_description(self) -> None:
        self.assertIn("getUser", self.html)
        self.assertIn("Fetch one user by identifier", self.html)

    def test_docs_operations_are_sorted_by_path_and_method(self) -> None:
        create_index = self.html.index("Create a user")
        get_index = self.html.index("Get a user")
        delete_index = self.html.index("Delete a user")
        self.assertLess(create_index, get_index)
        self.assertLess(get_index, delete_index)

    def test_docs_renders_parameters(self) -> None:
        self.assertIn("Parameters", self.html)
        self.assertIn("<code>id</code>", self.html)
        self.assertIn("<td>path</td>", self.html)
        self.assertIn("<td>query</td>", self.html)
        self.assertIn("#/components/schemas/UserId", self.html)

    def test_docs_renders_request_body(self) -> None:
        self.assertIn("Request Body", self.html)
        self.assertIn("New user payload", self.html)
        self.assertIn("application/json", self.html)
        self.assertIn("Request body required:</strong> yes", self.html)

    def test_docs_renders_responses_in_status_order(self) -> None:
        self.assertIn("User found", self.html)
        self.assertIn("User not found", self.html)
        self.assertIn("Unexpected error", self.html)
        self.assertLess(self.html.index("<code>200</code>"), self.html.index("<code>404</code>"))
        self.assertLess(self.html.index("<code>404</code>"), self.html.index("<code>default</code>"))

    def test_docs_renders_security_requirements(self) -> None:
        self.assertIn("bearerAuth (users:read)", self.html)

    def test_docs_renders_servers(self) -> None:
        self.assertIn("https://api.example.test", self.html)
        self.assertIn("Production", self.html)

    def test_docs_renders_tags(self) -> None:
        self.assertIn("<strong>users</strong>", self.html)
        self.assertIn("User operations", self.html)

    def test_docs_renders_empty_operation_message(self) -> None:
        app = make_openapi_app(
            {"openapi": "3.1.0", "info": {"title": "Empty", "version": "1.0"}, "paths": {}}
        )
        _, _, _, body = invoke(app, DOCS_PATH)
        self.assertIn("No operations documented.", body.decode("utf-8"))

    def test_docs_has_no_external_assets(self) -> None:
        lower = self.html.lower()
        self.assertNotIn("<script", lower)
        self.assertNotIn("<link", lower)
        self.assertNotIn("src=", lower)
        self.assertNotIn("href=", lower)
        self.assertNotIn("@import", lower)
        self.assertNotIn("url(", lower)
        self.assertNotIn("cdn.", lower)

    def test_docs_csp_is_strict(self) -> None:
        csp = self.headers["content-security-policy"]
        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'none'", csp)
        self.assertIn("img-src 'none'", csp)
        self.assertIn("font-src 'none'", csp)
        self.assertIn("connect-src 'none'", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertIn("form-action 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)

    def test_docs_style_nonce_matches_csp_nonce(self) -> None:
        match = re.search(r'<style nonce="([^"]+)">', self.html)
        self.assertIsNotNone(match)
        nonce = match.group(1)
        self.assertIn(f"style-src 'nonce-{nonce}'", self.headers["content-security-policy"])

    def test_docs_head_same_headers_and_empty_body(self) -> None:
        status, headers, _, body = invoke(self.app, DOCS_PATH, "HEAD")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, b"")
        self.assertEqual(headers["content-length"], str(len(self.body)))
        self.assertEqual(headers["etag"], self.headers["etag"])
        self.assertEqual(headers["content-type"], HTML_CONTENT_TYPE)

    def test_docs_trailing_slash(self) -> None:
        status, headers, _, _ = invoke(self.app, "/docs/")
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["content-type"], HTML_CONTENT_TYPE)

    def test_docs_percent_encoded_path(self) -> None:
        status, _, _, body = invoke(self.app, "/%64ocs")
        self.assertEqual(status, "200 OK")
        self.assertIn(b"FlowForge API", body)

    def test_docs_etag_differs_from_openapi_etag(self) -> None:
        _, json_headers, _, _ = invoke(self.app, OPENAPI_PATH)
        self.assertNotEqual(json_headers["etag"], self.headers["etag"])

    def test_docs_cache_control(self) -> None:
        self.assertEqual(self.headers["cache-control"], DOCS_CACHE_CONTROL)


class EscapingSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = make_openapi_app(malicious_document())
        _, self.headers, _, body = invoke(self.app, DOCS_PATH)
        self.html = body.decode("utf-8")

    def test_malicious_title_is_escaped(self) -> None:
        self.assertNotIn('<script>alert("title")</script>', self.html)
        self.assertIn("&lt;script&gt;alert(&quot;title&quot;)&lt;/script&gt;", self.html)

    def test_malicious_version_is_escaped(self) -> None:
        self.assertNotIn("<b>v1</b>", self.html)
        self.assertIn("&lt;b&gt;v1&lt;/b&gt;", self.html)

    def test_malicious_info_description_is_escaped(self) -> None:
        self.assertNotIn("<img src=x", self.html)
        self.assertIn("&lt;img src=x onerror=alert(&quot;desc&quot;)&gt;", self.html)

    def test_malicious_summary_is_escaped_with_quotes(self) -> None:
        self.assertNotIn("<svg onload", self.html)
        self.assertIn("&lt;svg onload=alert(&#x27;summary&#x27;)&gt;", self.html)

    def test_malicious_path_is_escaped(self) -> None:
        self.assertNotIn("/items/<img", self.html)
        self.assertIn("/items/&lt;img src=x onerror=alert(1)&gt;", self.html)

    def test_malicious_operation_id_and_description_are_escaped(self) -> None:
        self.assertNotIn("op<script>", self.html)
        self.assertIn("op&lt;script&gt;", self.html)
        self.assertIn("&lt;script&gt;operation description&lt;/script&gt;", self.html)

    def test_malicious_tag_is_escaped(self) -> None:
        self.assertNotIn("<tag>", self.html)
        self.assertIn("&lt;tag&gt;", self.html)
        self.assertIn("&lt;i&gt;tag description&lt;/i&gt;", self.html)

    def test_malicious_parameter_fields_are_escaped(self) -> None:
        self.assertNotIn("<param>", self.html)
        self.assertIn("&lt;param&gt;", self.html)
        self.assertIn("&lt;query&gt;", self.html)
        self.assertIn("&lt;ref&gt;", self.html)

    def test_malicious_parameter_type_list_is_escaped(self) -> None:
        self.assertNotIn("<type>", self.html)
        self.assertIn("&lt;type&gt; | null", self.html)

    def test_malicious_request_body_is_escaped(self) -> None:
        self.assertNotIn("<script>request body</script>", self.html)
        self.assertIn("&lt;script&gt;request body&lt;/script&gt;", self.html)
        self.assertNotIn("<media>", self.html)
        self.assertIn("&lt;media&gt;", self.html)

    def test_malicious_response_is_escaped(self) -> None:
        self.assertNotIn("<script>response description</script>", self.html)
        self.assertIn("&lt;script&gt;response description&lt;/script&gt;", self.html)
        self.assertNotIn("<200>", self.html)
        self.assertIn("&lt;200&gt;", self.html)
        self.assertIn("&lt;response-media&gt;", self.html)

    def test_malicious_server_is_escaped(self) -> None:
        self.assertNotIn("https://<evil>.example", self.html)
        self.assertIn("https://&lt;evil&gt;.example", self.html)
        self.assertIn("&lt;script&gt;server&lt;/script&gt;", self.html)

    def test_malicious_security_is_escaped(self) -> None:
        self.assertNotIn("<scheme>", self.html)
        self.assertIn("&lt;scheme&gt; (&lt;scope&gt;)", self.html)

    def test_malicious_document_contains_no_raw_script_tags(self) -> None:
        self.assertNotIn("<script", self.html.lower())
        self.assertNotIn("<svg", self.html.lower())
        self.assertNotIn("<img", self.html.lower())

    def test_malicious_document_csp_has_no_script_exception(self) -> None:
        csp = self.headers["content-security-policy"]
        self.assertIn("script-src 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)


class HealthEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = make_openapi_app(sample_document())

    def test_health_status_and_content_type(self) -> None:
        status, headers, _, _ = invoke(self.app, HEALTH_PATH)
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["content-type"], JSON_CONTENT_TYPE)

    def test_health_body(self) -> None:
        _, _, _, body = invoke(self.app, HEALTH_PATH)
        self.assertEqual(
            json.loads(body),
            {"status": "ok", "service": "flowforge", "version": "0.9.0"},
        )

    def test_health_cache_control_is_no_store(self) -> None:
        _, headers, _, _ = invoke(self.app, HEALTH_PATH)
        self.assertEqual(headers["cache-control"], HEALTH_CACHE_CONTROL)
        self.assertEqual(headers["cache-control"], "no-store")

    def test_health_has_no_etag(self) -> None:
        _, headers, _, _ = invoke(self.app, HEALTH_PATH)
        self.assertNotIn("etag", headers)

    def test_health_has_security_headers(self) -> None:
        _, headers, _, _ = invoke(self.app, HEALTH_PATH)
        self.assertIn("content-security-policy", headers)
        self.assertEqual(headers["x-content-type-options"], "nosniff")

    def test_health_head_has_empty_body_and_length(self) -> None:
        _, _, _, get_body = invoke(self.app, HEALTH_PATH)
        status, headers, _, body = invoke(self.app, HEALTH_PATH, "HEAD")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, b"")
        self.assertEqual(headers["content-length"], str(len(get_body)))

    def test_health_trailing_slash(self) -> None:
        status, _, _, body = invoke(self.app, "/health/")
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(body)["status"], "ok")

    def test_health_defaults_version_when_missing(self) -> None:
        app = make_openapi_app(
            {"openapi": "3.1.0", "info": {"title": "No Version"}, "paths": {}}
        )
        _, _, _, body = invoke(app, HEALTH_PATH)
        self.assertEqual(json.loads(body)["version"], "0.9.0")


class MethodHandlingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = make_openapi_app(sample_document())

    def assert_method_not_allowed(self, path: str, method: str) -> None:
        status, headers, raw_headers, body = invoke(self.app, path, method)
        self.assertEqual(status, "405 Method Not Allowed")
        self.assertEqual(headers["allow"], "GET, HEAD")
        self.assertEqual(headers["content-type"], JSON_CONTENT_TYPE)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertIn("content-security-policy", headers)
        self.assertIn(("Allow", "GET, HEAD"), raw_headers)
        self.assertEqual(json.loads(body)["error"]["code"], "METHOD_NOT_ALLOWED")

    def test_post_openapi_is_405(self) -> None:
        self.assert_method_not_allowed(OPENAPI_PATH, "POST")

    def test_put_docs_is_405(self) -> None:
        self.assert_method_not_allowed(DOCS_PATH, "PUT")

    def test_delete_health_is_405(self) -> None:
        self.assert_method_not_allowed(HEALTH_PATH, "DELETE")

    def test_patch_docs_is_405(self) -> None:
        self.assert_method_not_allowed(DOCS_PATH, "PATCH")

    def test_options_openapi_is_405(self) -> None:
        self.assert_method_not_allowed(OPENAPI_PATH, "OPTIONS")

    def test_trace_health_is_405(self) -> None:
        self.assert_method_not_allowed(HEALTH_PATH, "TRACE")

    def test_405_content_length_matches_body(self) -> None:
        _, headers, _, body = invoke(self.app, DOCS_PATH, "POST")
        self.assertEqual(headers["content-length"], str(len(body)))

    def test_unknown_path_post_standalone_returns_404(self) -> None:
        status, _, _, _ = invoke(self.app, "/unknown", "POST")
        self.assertEqual(status, "404 Not Found")

    def test_405_does_not_include_etag(self) -> None:
        _, headers, _, _ = invoke(self.app, OPENAPI_PATH, "POST")
        self.assertNotIn("etag", headers)


class FactoryAndMountTests(unittest.TestCase):
    def test_make_openapi_app_accepts_mapping(self) -> None:
        app = make_openapi_app(sample_document())
        self.assertIsInstance(app, OpenApiWSGIApp)

    def test_make_openapi_app_accepts_builder(self) -> None:
        builder = OpenApiBuilder("Builder API", "2.0.0")
        app = make_openapi_app(builder)
        _, _, _, body = invoke(app, OPENAPI_PATH)
        self.assertEqual(json.loads(body)["info"]["title"], "Builder API")

    def test_make_openapi_app_accepts_builder_keyword(self) -> None:
        builder = OpenApiBuilder("Keyword API", "2.1.0")
        app = make_openapi_app(builder=builder)
        _, _, _, body = invoke(app, OPENAPI_PATH)
        self.assertEqual(json.loads(body)["info"]["version"], "2.1.0")

    def test_make_openapi_app_requires_document(self) -> None:
        with self.assertRaises(TypeError):
            make_openapi_app()

    def test_make_openapi_app_rejects_document_and_builder(self) -> None:
        with self.assertRaises(TypeError):
            make_openapi_app(sample_document(), builder=OpenApiBuilder())

    def test_openapi_wsgi_app_rejects_non_mapping(self) -> None:
        with self.assertRaises(TypeError):
            OpenApiWSGIApp(document=42)  # type: ignore[arg-type]

    def test_openapi_wsgi_app_rejects_non_callable_application(self) -> None:
        with self.assertRaises(TypeError):
            OpenApiWSGIApp(document=sample_document(), application=42)  # type: ignore[arg-type]

    def test_factory_aliases(self) -> None:
        self.assertIs(create_openapi_app, make_openapi_app)
        self.assertIs(make_openapi_wsgi_app, make_openapi_app)
        self.assertIs(OpenApiDocsApp, OpenApiWSGIApp)

    def test_mounted_app_delegates_unknown_path(self) -> None:
        seen: dict[str, Any] = {}

        def downstream(environ: dict[str, Any], start_response: Any) -> list[bytes]:
            seen["path"] = environ["PATH_INFO"]
            seen["method"] = environ["REQUEST_METHOD"]
            start_response(
                "201 Created",
                [("Content-Type", "text/plain"), ("X-Downstream", "yes")],
            )
            return [b"downstream body"]

        app = mount_openapi(downstream, sample_document())
        status, headers, _, body = invoke(app, "/custom/path", "POST")
        self.assertEqual(status, "201 Created")
        self.assertEqual(headers["x-downstream"], "yes")
        self.assertEqual(body, b"downstream body")
        self.assertEqual(seen, {"path": "/custom/path", "method": "POST"})

    def test_mounted_app_intercepts_owned_routes(self) -> None:
        called = False

        def downstream(environ: dict[str, Any], start_response: Any) -> list[bytes]:
            nonlocal called
            called = True
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"downstream"]

        app = mount_openapi(downstream, sample_document())
        for path in (OPENAPI_PATH, DOCS_PATH, HEALTH_PATH):
            with self.subTest(path=path):
                status, _, _, body = invoke(app, path)
                self.assertEqual(status, "200 OK")
                self.assertNotEqual(body, b"downstream")
        self.assertFalse(called)

    def test_mount_openapi_accepts_reversed_arguments(self) -> None:
        def downstream(environ: dict[str, Any], start_response: Any) -> list[bytes]:
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"reversed"]

        app = mount_openapi(sample_document(), downstream)
        status, _, _, body = invoke(app, "/elsewhere")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, b"reversed")

    def test_mount_openapi_rejects_invalid_application(self) -> None:
        with self.assertRaises(TypeError):
            mount_openapi(42, sample_document())  # type: ignore[arg-type]

    def test_mounted_app_preserves_encoded_path_for_downstream(self) -> None:
        received: dict[str, Any] = {}

        def downstream(environ: dict[str, Any], start_response: Any) -> list[bytes]:
            received["path"] = environ["PATH_INFO"]
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]

        app = mount_openapi(downstream, sample_document())
        status, _, _, body = invoke(app, "/other%20route")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, b"ok")
        self.assertEqual(received["path"], "/other%20route")

    def test_mounted_app_preserves_environ_for_downstream(self) -> None:
        received: dict[str, Any] = {}

        def downstream(environ: dict[str, Any], start_response: Any) -> list[bytes]:
            received.update(environ)
            start_response("204 No Content", [])
            return []

        app = make_openapi_app(sample_document(), application=downstream)
        status, _, _, body = invoke(app, "/other", "DELETE", {"HTTP_X_TEST": "value"})
        self.assertEqual(status, "204 No Content")
        self.assertEqual(body, b"")
        self.assertEqual(received["HTTP_X_TEST"], "value")

    def test_standalone_unknown_path_never_calls_downstream(self) -> None:
        app = OpenApiWSGIApp(document=sample_document())
        status, _, _, body = invoke(app, "/not-owned")
        self.assertEqual(status, "404 Not Found")
        self.assertIn(b"NOT_FOUND", body)

    def test_mounted_unknown_path_with_head_delegates(self) -> None:
        def downstream(environ: dict[str, Any], start_response: Any) -> list[bytes]:
            start_response(
                "200 OK",
                [("Content-Type", "text/plain"), ("X-Method", environ["REQUEST_METHOD"])],
            )
            return []

        app = mount_openapi(downstream, sample_document())
        status, headers, _, body = invoke(app, "/head-route", "HEAD")
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["x-method"], "HEAD")
        self.assertEqual(body, b"")


if __name__ == "__main__":
    unittest.main()
