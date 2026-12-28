"""Standard-library tests for the FlowForge zero-build monitoring dashboard."""

from __future__ import annotations

import io
import json
import re
import unittest
from dataclasses import FrozenInstanceError
from typing import Any
from unittest.mock import patch

from flowforge import (
    DASHBOARD_ASSET_PREFIX,
    DASHBOARD_PATH,
    DASHBOARD_SCRIPT_PATH,
    DASHBOARD_STYLESHEET_PATH,
    DEFAULT_API_BASE,
    DEFAULT_DASHBOARD_TITLE,
    DEFAULT_REFRESH_INTERVAL_SECONDS,
    DashboardConfig,
    DashboardConfigurationError,
    DashboardError,
    DashboardWSGIApp,
    FlowForgeError,
    HandlerRegistry,
    InMemoryOutbox,
    InMemoryRunRepository,
    InMemoryWorkflowRepository,
    WorkflowRunner,
    WorkflowService,
    create_dashboard_app,
    create_wsgi_app,
    mount_dashboard,
    register_builtin_nodes,
)


def invoke_wsgi(
    application: Any,
    method: str,
    path: str,
    *,
    query_string: str = "",
) -> tuple[int, dict[str, str], bytes]:
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query_string,
        "wsgi.input": io.BytesIO(b""),
        "wsgi.url_scheme": "http",
        "SERVER_NAME": "testserver",
        "SERVER_PORT": "80",
    }
    captured: dict[str, Any] = {}

    def start_response(
        status: str,
        response_headers: list[tuple[str, str]],
        exc_info: Any = None,
    ) -> Any:
        captured["status"] = status
        captured["headers"] = response_headers
        return lambda data: None

    body = b"".join(application(environ, start_response))
    status_code = int(captured["status"].split(" ", 1)[0])
    headers = {name.lower(): value for name, value in captured["headers"]}
    return status_code, headers, body


class RecordingWSGIApp:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, environ: dict[str, Any], start_response: Any) -> list[bytes]:
        self.calls.append(dict(environ))
        body = b'{"delegated":true}'
        start_response(
            "200 OK",
            [
                ("Content-Type", "application/json; charset=utf-8"),
                ("Content-Length", str(len(body))),
            ],
        )
        return [body]


def workflow_payload(workflow_id: str = "orders") -> dict[str, Any]:
    return {
        "id": workflow_id,
        "name": "Orders",
        "version": "1",
        "description": "Order processing workflow",
        "nodes": [
            {"id": "start", "type": "trigger", "config": {"kind": "manual"}},
            {
                "id": "prepare",
                "type": "action",
                "config": {"kind": "set_fields", "fields": {"status": {"const": "ready"}}},
            },
        ],
        "edges": [{"source": "start", "target": "prepare"}],
    }


def make_service() -> WorkflowService:
    registry = register_builtin_nodes(HandlerRegistry())
    runner = WorkflowRunner(registry)
    workflows = InMemoryWorkflowRepository()
    outbox = InMemoryOutbox()
    runs = InMemoryRunRepository(outbox)
    return WorkflowService(
        workflows,
        runner,
        registry,
        run_repository=runs,
        outbox=outbox,
    )


class DashboardConfigTests(unittest.TestCase):
    def test_defaults_and_immutability(self) -> None:
        config = DashboardConfig()
        self.assertEqual(config.api_base, DEFAULT_API_BASE)
        self.assertEqual(
            config.refresh_interval_seconds,
            DEFAULT_REFRESH_INTERVAL_SECONDS,
        )
        self.assertEqual(config.title, DEFAULT_DASHBOARD_TITLE)
        self.assertEqual(DashboardConfig(), config)
        with self.assertRaises(FrozenInstanceError):
            config.title = "Changed"  # type: ignore[misc]

    def test_configuration_normalizes_valid_values(self) -> None:
        config = DashboardConfig(
            api_base="/gateway/api/v1/",
            refresh_interval_seconds=3600,
            title="  Night Ops  ",
        )
        self.assertEqual(config.api_base, "/gateway/api/v1")
        self.assertEqual(config.refresh_interval_seconds, 3600)
        self.assertEqual(config.title, "Night Ops")
        self.assertEqual(DashboardConfig(api_base="/").api_base, "/")
        self.assertEqual(
            DashboardConfig(api_base="https://API.Example.com:8443/base/").api_base,
            "https://api.example.com:8443/base",
        )
        self.assertEqual(
            DashboardConfig(api_base="http://[::1]:8080/api/v1").api_base,
            "http://[::1]:8080/api/v1",
        )

    def test_invalid_refresh_intervals_are_rejected(self) -> None:
        invalid_values: tuple[object, ...] = (0, -1, 1.5, True, "15", 3601)
        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaises(DashboardConfigurationError) as caught:
                    DashboardConfig(refresh_interval_seconds=value)  # type: ignore[arg-type]
                self.assertIsInstance(caught.exception, DashboardError)
                self.assertIsInstance(caught.exception, FlowForgeError)
                self.assertIsInstance(caught.exception, ValueError)
                self.assertEqual(caught.exception.code, "DASHBOARD_CONFIGURATION_ERROR")
                self.assertEqual(
                    caught.exception.details,
                    {"field": "refresh_interval_seconds"},
                )

    def test_invalid_titles_are_rejected(self) -> None:
        invalid_values: tuple[object, ...] = (
            "",
            "   ",
            "x" * 161,
            "line\nbreak",
            "null\x00byte",
            123,
        )
        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaises(DashboardConfigurationError) as caught:
                    DashboardConfig(title=value)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.details, {"field": "title"})

    def test_unsafe_api_bases_are_rejected_without_echoing_credentials(self) -> None:
        invalid_values = (
            "",
            "api/v1",
            "//evil.example/api",
            "ftp://example.com/api",
            "https://user:super-secret@example.com/api",
            "https://example.com/api?token=super-secret",
            "https://example.com/api#fragment",
            "https://example.com/../api",
            "https://example.com/api%2f..%2fsecret",
            "/api\\v1",
            "/api v1",
            "https://example.com:/api",
            "http://[::1]:99999/api",
            "https:///missing-host",
        )
        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaises(DashboardConfigurationError) as caught:
                    DashboardConfig(api_base=value)
                self.assertEqual(caught.exception.details, {"field": "api_base"})
                self.assertNotIn("super-secret", str(caught.exception))
                self.assertNotIn("super-secret", repr(caught.exception.details))


class DashboardPageTests(unittest.TestCase):
    def test_page_contains_monitoring_sections_and_controls(self) -> None:
        app = create_dashboard_app()
        status, headers, body = invoke_wsgi(app, "GET", DASHBOARD_PATH)
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
        page = body.decode("utf-8")
        for marker in (
            "<!doctype html>",
            "FlowForge Dashboard",
            'id="health-status"',
            'id="search-input"',
            'id="status-filter"',
            'id="refresh-toggle"',
            'id="workflow-list"',
            'id="runs-body"',
            'id="node-rows"',
            "Workflows",
            "Recent runs",
            "Run details",
            "Node executions",
            "Pause auto-refresh",
            "All statuses",
        ):
            self.assertIn(marker, page)
        self.assertIn(f'href="{DASHBOARD_STYLESHEET_PATH}"', page)
        self.assertIn(f'src="{DASHBOARD_SCRIPT_PATH}"', page)

    def test_custom_configuration_is_reflected_in_page(self) -> None:
        config = DashboardConfig(
            api_base="/gateway/api/v1",
            refresh_interval_seconds=7,
            title="Night Operations",
        )
        status, _headers, body = invoke_wsgi(
            create_dashboard_app(config),
            "GET",
            DASHBOARD_PATH,
        )
        self.assertEqual(status, 200)
        page = body.decode("utf-8")
        self.assertIn("<title>Night Operations</title>", page)
        self.assertIn("<h1>Night Operations</h1>", page)
        self.assertIn('data-api-base="/gateway/api/v1"', page)
        self.assertIn('data-refresh-interval="7"', page)

    def test_title_is_html_escaped_to_prevent_xss(self) -> None:
        malicious_title = '"><script>alert("xss")</script><img src=x onerror=alert(1)>'
        config = DashboardConfig(title=malicious_title)
        _status, _headers, body = invoke_wsgi(
            create_dashboard_app(config),
            "GET",
            DASHBOARD_PATH,
        )
        page = body.decode("utf-8")
        self.assertNotIn('<script>alert("xss")</script>', page)
        self.assertNotIn("<img src=x onerror=alert(1)>", page)
        self.assertIn(
            "&quot;&gt;&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;",
            page,
        )
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", page)
        self.assertEqual(len(re.findall(r"<script\b", page, flags=re.I)), 1)

    def test_html_contains_no_inline_scripts_styles_or_handlers(self) -> None:
        _status, _headers, body = invoke_wsgi(
            create_dashboard_app(),
            "GET",
            DASHBOARD_PATH,
        )
        page = body.decode("utf-8")
        self.assertNotIn("<style", page.lower())
        self.assertNotRegex(page, r"\sstyle\s*=")
        self.assertNotRegex(page, r"\son[a-z]+\s*=")
        script_tags = re.findall(r"<script\b([^>]*)>", page, flags=re.I)
        self.assertEqual(script_tags, [f' src="{DASHBOARD_SCRIPT_PATH}" defer'])
        link_tags = re.findall(r"<link\b([^>]*)>", page, flags=re.I)
        self.assertEqual(
            link_tags,
            [f' rel="stylesheet" href="{DASHBOARD_STYLESHEET_PATH}"'],
        )


class DashboardAssetTests(unittest.TestCase):
    def test_assets_are_served_locally_without_cdn_or_build_step(self) -> None:
        app = create_dashboard_app()
        css_status, css_headers, css_body = invoke_wsgi(
            app,
            "GET",
            DASHBOARD_STYLESHEET_PATH,
        )
        js_status, js_headers, js_body = invoke_wsgi(
            app,
            "GET",
            DASHBOARD_SCRIPT_PATH,
        )
        self.assertEqual(css_status, 200)
        self.assertEqual(js_status, 200)
        self.assertEqual(css_headers["content-type"], "text/css; charset=utf-8")
        self.assertEqual(js_headers["content-type"], "text/javascript; charset=utf-8")

        css = css_body.decode("utf-8")
        script = js_body.decode("utf-8")
        self.assertIn(".dashboard-grid", css)
        self.assertIn(".status-succeeded", css)
        self.assertNotIn("@import", css)
        self.assertNotIn("http://", css)
        self.assertNotIn("https://", css)
        self.assertNotIn("url(", css.lower())

        for marker in (
            "fetch(",
            "AbortController",
            "setInterval",
            "clearInterval",
            "textContent",
            "encodeURIComponent",
            "/workflows?limit=100",
            "/runs?limit=100",
            "/runs/${encodeURIComponent(runId)}",
            "/health",
            "statusQuery",
            "Pause auto-refresh",
            "Resume auto-refresh",
        ):
            self.assertIn(marker, script)
        for forbidden in (
            "http://",
            "https://",
            "//cdn",
            "unpkg",
            "jsdelivr",
        ):
            self.assertNotIn(forbidden, script.lower())

    def test_client_rendering_avoids_unsafe_html_sinks(self) -> None:
        _status, _headers, body = invoke_wsgi(
            create_dashboard_app(),
            "GET",
            DASHBOARD_SCRIPT_PATH,
        )
        script = body.decode("utf-8")
        for forbidden in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
        ):
            self.assertNotIn(forbidden, script)
        self.assertIn("createTextElement", script)
        self.assertIn("node.textContent = value", script)
        self.assertIn('setAttribute("aria-label"', script)

    def test_client_handles_errors_and_empty_states(self) -> None:
        _status, _headers, body = invoke_wsgi(
            create_dashboard_app(),
            "GET",
            DASHBOARD_SCRIPT_PATH,
        )
        script = body.decode("utf-8")
        for message in (
            "Request timed out",
            "Network request failed",
            "Unable to load workflows",
            "No workflows have been created yet.",
            "Unable to load recent runs",
            "No runs have been recorded yet.",
            "No runs match the selected status.",
            "No runs match the current search.",
            "No node executions were recorded for this run.",
            "No workflows match the current search.",
        ):
            self.assertIn(message, script)
        self.assertIn("response.ok", script)
        self.assertIn("payload.error", script)


class DashboardSecurityTests(unittest.TestCase):
    def test_strict_csp_and_security_headers_cover_all_responses(self) -> None:
        app = create_dashboard_app()
        for path in (
            DASHBOARD_PATH,
            DASHBOARD_STYLESHEET_PATH,
            DASHBOARD_SCRIPT_PATH,
            "/dashboard/missing",
        ):
            with self.subTest(path=path):
                status, headers, _body = invoke_wsgi(app, "GET", path)
                if path == "/dashboard/missing":
                    self.assertEqual(status, 404)
                else:
                    self.assertEqual(status, 200)
                csp = headers["content-security-policy"]
                directives = {
                    part.strip().split(" ", 1)[0]: part.strip().split(" ", 1)[1]
                    if " " in part.strip()
                    else ""
                    for part in csp.split(";")
                    if part.strip()
                }
                self.assertEqual(directives["default-src"], "'none'")
                self.assertEqual(directives["base-uri"], "'none'")
                self.assertEqual(directives["form-action"], "'none'")
                self.assertEqual(directives["frame-ancestors"], "'none'")
                self.assertEqual(directives["object-src"], "'none'")
                self.assertEqual(directives["script-src"], "'self'")
                self.assertEqual(directives["style-src"], "'self'")
                self.assertEqual(directives["connect-src"], "'self'")
                self.assertNotIn("unsafe-inline", csp)
                self.assertNotIn("unsafe-eval", csp)
                self.assertNotIn(" *", csp)
                self.assertEqual(headers["x-content-type-options"], "nosniff")
                self.assertEqual(headers["x-frame-options"], "DENY")
                self.assertEqual(headers["referrer-policy"], "no-referrer")
                self.assertEqual(headers["cache-control"], "no-store")
                self.assertEqual(headers["cross-origin-opener-policy"], "same-origin")
                self.assertIn("camera=()", headers["permissions-policy"])

    def test_absolute_api_base_adds_only_origin_to_connect_src(self) -> None:
        config = DashboardConfig(api_base="https://api.example.com:9443/api/v1")
        status, headers, _body = invoke_wsgi(
            create_dashboard_app(config),
            "GET",
            DASHBOARD_PATH,
        )
        self.assertEqual(status, 200)
        csp = headers["content-security-policy"]
        self.assertIn("connect-src 'self' https://api.example.com:9443", csp)
        self.assertNotIn("/api/v1", csp)

    def test_unexpected_errors_return_generic_500_without_secret_details(self) -> None:
        app = create_dashboard_app()
        with patch.object(
            DashboardWSGIApp,
            "_dispatch_dashboard",
            side_effect=RuntimeError("internal-secret-value"),
        ), self.assertLogs("flowforge.app.dashboard", level="ERROR"):
            status, headers, body = invoke_wsgi(app, "GET", DASHBOARD_PATH)
        self.assertEqual(status, 500)
        self.assertEqual(body, b"Internal server error\n")
        self.assertNotIn(b"internal-secret-value", body)
        self.assertIn("default-src 'none'", headers["content-security-policy"])


class DashboardRoutingTests(unittest.TestCase):
    def test_dashboard_trailing_slash_is_supported(self) -> None:
        self.assertTrue(DASHBOARD_STYLESHEET_PATH.startswith(DASHBOARD_ASSET_PREFIX))
        self.assertTrue(DASHBOARD_SCRIPT_PATH.startswith(DASHBOARD_ASSET_PREFIX))
        status, headers, body = invoke_wsgi(
            create_dashboard_app(),
            "GET",
            f"{DASHBOARD_PATH}/",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
        self.assertIn(b"FlowForge Dashboard", body)

    def test_unknown_routes_and_assets_return_404(self) -> None:
        app = create_dashboard_app()
        for path in (
            "/dashboard/missing",
            "/dashboard/assets/missing.js",
            "/dashboard/assets/%2e%2e%2fdashboard.js",
            "/dashboard/assets/..%2fdashboard.js",
            "/dashboard/assets/dashboard.js/extra",
        ):
            with self.subTest(path=path):
                status, headers, body = invoke_wsgi(app, "GET", path)
                self.assertEqual(status, 404)
                self.assertEqual(headers["content-type"], "text/plain; charset=utf-8")
                self.assertEqual(body, b"Not found\n")
                self.assertIn("default-src 'none'", headers["content-security-policy"])

    def test_write_methods_return_405_with_allow_header(self) -> None:
        app = create_dashboard_app()
        for method, path in (
            ("POST", DASHBOARD_PATH),
            ("DELETE", DASHBOARD_STYLESHEET_PATH),
            ("PUT", DASHBOARD_SCRIPT_PATH),
        ):
            with self.subTest(method=method, path=path):
                status, headers, body = invoke_wsgi(app, method, path)
                self.assertEqual(status, 405)
                self.assertEqual(headers["allow"], "GET, HEAD")
                self.assertEqual(body, b"Method not allowed\n")

    def test_head_requests_return_headers_without_body(self) -> None:
        app = create_dashboard_app()
        for path in (DASHBOARD_PATH, DASHBOARD_STYLESHEET_PATH, DASHBOARD_SCRIPT_PATH):
            with self.subTest(path=path):
                get_status, get_headers, get_body = invoke_wsgi(app, "GET", path)
                head_status, head_headers, head_body = invoke_wsgi(app, "HEAD", path)
                self.assertEqual(get_status, 200)
                self.assertEqual(head_status, 200)
                self.assertEqual(head_body, b"")
                self.assertEqual(head_headers["content-length"], str(len(get_body)))
                self.assertEqual(
                    head_headers["content-type"],
                    get_headers["content-type"],
                )

    def test_standalone_dashboard_returns_404_for_other_routes(self) -> None:
        app = create_dashboard_app()
        status, headers, body = invoke_wsgi(app, "GET", "/health")
        self.assertEqual(status, 404)
        self.assertEqual(body, b"Not found\n")
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        head_status, _head_headers, head_body = invoke_wsgi(app, "HEAD", "/health")
        self.assertEqual(head_status, 404)
        self.assertEqual(head_body, b"")

    def test_mount_dashboard_delegates_non_dashboard_paths(self) -> None:
        delegate = RecordingWSGIApp()
        config = DashboardConfig(title="Mounted")
        mounted = mount_dashboard(delegate, config)
        status, _headers, body = invoke_wsgi(
            mounted,
            "GET",
            "/health",
            query_string="verbose=1",
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"delegated":true}')
        self.assertEqual(len(delegate.calls), 1)
        self.assertEqual(delegate.calls[0]["PATH_INFO"], "/health")
        self.assertEqual(delegate.calls[0]["QUERY_STRING"], "verbose=1")

        dashboard_status, dashboard_headers, dashboard_body = invoke_wsgi(
            mounted,
            "GET",
            DASHBOARD_PATH,
        )
        self.assertEqual(dashboard_status, 200)
        self.assertEqual(dashboard_headers["content-type"], "text/html; charset=utf-8")
        self.assertIn(b"Mounted", dashboard_body)
        self.assertEqual(len(delegate.calls), 1)

        missing_status, _missing_headers, _missing_body = invoke_wsgi(
            mounted,
            "GET",
            "/dashboard/missing",
        )
        self.assertEqual(missing_status, 404)
        self.assertEqual(len(delegate.calls), 1)

        delegated_post_status, _post_headers, _post_body = invoke_wsgi(
            mounted,
            "POST",
            "/api/v1/workflows",
        )
        self.assertEqual(delegated_post_status, 200)
        self.assertEqual(len(delegate.calls), 2)
        self.assertEqual(delegate.calls[1]["REQUEST_METHOD"], "POST")

    def test_mount_and_app_validate_constructor_arguments(self) -> None:
        with self.assertRaises(TypeError):
            mount_dashboard(None)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            DashboardWSGIApp(config="invalid")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            DashboardWSGIApp(application="invalid")  # type: ignore[arg-type]
        delegate = RecordingWSGIApp()
        mounted = mount_dashboard(delegate)
        self.assertIsInstance(mounted, DashboardWSGIApp)
        self.assertEqual(mounted.config, DashboardConfig())
        self.assertEqual(mounted.application, delegate)

    def test_mounted_dashboard_preserves_existing_rest_api_paths(self) -> None:
        service = make_service()
        service.create_workflow(workflow_payload())
        run = service.run_workflow("orders", {"customer": "Ada"}, run_id="run-001")
        self.assertEqual(run.status.value, "succeeded")

        api_app = create_wsgi_app(service)
        mounted = mount_dashboard(api_app)

        dashboard_status, _dashboard_headers, _dashboard_body = invoke_wsgi(
            mounted,
            "GET",
            DASHBOARD_PATH,
        )
        self.assertEqual(dashboard_status, 200)

        health_status, _health_headers, health_body = invoke_wsgi(
            mounted,
            "GET",
            "/health",
        )
        self.assertEqual(health_status, 200)
        health = json.loads(health_body.decode("utf-8"))
        self.assertEqual(health["status"], "ok")

        workflows_status, _workflows_headers, workflows_body = invoke_wsgi(
            mounted,
            "GET",
            "/api/v1/workflows",
        )
        self.assertEqual(workflows_status, 200)
        workflows = json.loads(workflows_body.decode("utf-8"))
        self.assertEqual([item["id"] for item in workflows["items"]], ["orders"])

        runs_status, _runs_headers, runs_body = invoke_wsgi(
            mounted,
            "GET",
            "/api/v1/runs",
            query_string="limit=100&status=succeeded",
        )
        self.assertEqual(runs_status, 200)
        runs = json.loads(runs_body.decode("utf-8"))
        self.assertEqual([item["run_id"] for item in runs["items"]], ["run-001"])

        detail_status, _detail_headers, detail_body = invoke_wsgi(
            mounted,
            "GET",
            "/api/v1/runs/run-001",
        )
        self.assertEqual(detail_status, 200)
        detail = json.loads(detail_body.decode("utf-8"))
        self.assertIn("start", detail["node_runs"])
        self.assertEqual(detail["node_runs"]["start"]["status"], "succeeded")
        self.assertIsInstance(detail["node_runs"]["start"]["duration"], float)


if __name__ == "__main__":
    unittest.main()
