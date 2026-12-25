"""Standard-library tests for the FlowForge application, WSGI API, and CLI."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from flowforge import (
    ConflictError,
    HandlerRegistry,
    InMemoryOutbox,
    InMemoryRunRepository,
    InMemoryWorkflowRepository,
    NodeDefinition,
    NotFoundError,
    RunStatus,
    SQLiteStore,
    WorkflowDefinition,
    WorkflowRunner,
    WorkflowService,
    create_wsgi_app,
    register_builtin_nodes,
)
from flowforge.app import ValidationError as ApplicationValidationError
from flowforge.cli import main as cli_main


def workflow_payload(
    workflow_id: str = "orders",
    *,
    version: str = "1",
    include_action: bool = True,
) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = [
        {"id": "start", "type": "trigger", "config": {"kind": "manual"}},
    ]
    edges: list[dict[str, str]] = []
    if include_action:
        nodes.append(
            {
                "id": "prepare",
                "type": "action",
                "config": {
                    "kind": "set_fields",
                    "fields": {
                        "static": {"const": "ok"},
                        "received": {"path": "start.name", "default": None},
                    },
                },
            }
        )
        edges.append({"source": "start", "target": "prepare"})
    return {
        "id": workflow_id,
        "name": "Orders",
        "version": version,
        "nodes": nodes,
        "edges": edges,
    }


def make_service() -> tuple[
    WorkflowService,
    InMemoryWorkflowRepository,
    InMemoryRunRepository,
    InMemoryOutbox,
]:
    registry = register_builtin_nodes(HandlerRegistry())
    runner = WorkflowRunner(registry)
    workflows = InMemoryWorkflowRepository()
    outbox = InMemoryOutbox()
    runs = InMemoryRunRepository(outbox)
    service = WorkflowService(
        workflows,
        runner,
        registry,
        run_repository=runs,
        outbox=outbox,
    )
    return service, workflows, runs, outbox


def invoke_wsgi(
    application: Any,
    method: str,
    path: str,
    *,
    body: Any | None = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
    query_string: str = "",
    include_content_length: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    if raw_body is not None:
        request_body = raw_body
    elif body is not None:
        request_body = json.dumps(body).encode("utf-8")
    else:
        request_body = b""
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query_string,
        "wsgi.input": io.BytesIO(request_body),
        "wsgi.url_scheme": "http",
        "SERVER_NAME": "testserver",
        "SERVER_PORT": "80",
    }
    if include_content_length:
        environ["CONTENT_LENGTH"] = str(len(request_body))
    for name, value in (headers or {}).items():
        key = name.upper().replace("-", "_")
        if key not in {"CONTENT_TYPE", "CONTENT_LENGTH"}:
            key = f"HTTP_{key}"
        environ[key] = value
    captured: dict[str, Any] = {}

    def start_response(
        status: str,
        response_headers: list[tuple[str, str]],
        exc_info: Any = None,
    ) -> Any:
        captured["status"] = status
        captured["headers"] = dict(response_headers)
        return lambda data: None

    chunks = application(environ, start_response)
    response_body = b"".join(chunks)
    status_code = int(captured["status"].split(" ", 1)[0])
    normalized_headers = {
        name.lower(): value for name, value in captured["headers"].items()
    }
    return status_code, normalized_headers, response_body


def response_json(body: bytes) -> Any:
    return json.loads(body.decode("utf-8"))


class WorkflowServiceTests(unittest.TestCase):
    def test_create_get_list_update_delete_workflow(self) -> None:
        service, workflows, _runs, _outbox = make_service()
        created = service.create_workflow(workflow_payload("alpha"))
        self.assertEqual(created.id, "alpha")
        self.assertEqual(service.get_workflow("alpha"), created)
        self.assertEqual(service.list_workflows().total, 1)

        updated = service.update_workflow(
            "alpha",
            workflow_payload("alpha", version="2"),
        )
        self.assertEqual(updated.version, "2")
        self.assertEqual(workflows.get_version("alpha"), 2)

        service.delete_workflow("alpha")
        with self.assertRaises(NotFoundError):
            service.get_workflow("alpha")

    def test_list_workflows_paginates(self) -> None:
        service, _workflows, _runs, _outbox = make_service()
        for workflow_id in ("alpha", "beta", "gamma"):
            service.create_workflow(workflow_payload(workflow_id))
        first = service.list_workflows(limit=2, offset=0)
        second = service.list_workflows(limit=2, offset=2)
        self.assertEqual([item.id for item in first], ["alpha", "beta"])
        self.assertEqual(first.total, 3)
        self.assertTrue(first.has_more)
        self.assertEqual([item.id for item in second], ["gamma"])
        self.assertFalse(second.has_more)

    def test_create_conflict(self) -> None:
        service, _workflows, _runs, _outbox = make_service()
        service.create_workflow(workflow_payload())
        with self.assertRaises(ConflictError) as caught:
            service.create_workflow(workflow_payload())
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.code, "WORKFLOW_ALREADY_EXISTS")

    def test_validation_rejects_cycles(self) -> None:
        service, _workflows, _runs, _outbox = make_service()
        payload = {
            "id": "cycle",
            "nodes": [
                {"id": "one", "type": "trigger", "config": {"kind": "manual"}},
                {"id": "two", "type": "action", "config": {"kind": "set_fields", "fields": {}}},
            ],
            "edges": [
                {"source": "one", "target": "two"},
                {"source": "two", "target": "one"},
            ],
        }
        with self.assertRaises(ApplicationValidationError) as caught:
            service.create_workflow(payload)
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(caught.exception.code, "CYCLE_DETECTED")

    def test_validation_rejects_unknown_node_kind(self) -> None:
        service, _workflows, _runs, _outbox = make_service()
        payload = {
            "id": "unknown-kind",
            "nodes": [{"id": "start", "type": "action", "config": {"kind": "missing"}}],
        }
        with self.assertRaises(ApplicationValidationError) as caught:
            service.create_workflow(payload)
        self.assertEqual(caught.exception.code, "UNKNOWN_NODE_KIND")

    def test_validation_wraps_domain_errors(self) -> None:
        service, _workflows, _runs, _outbox = make_service()
        with self.assertRaises(ApplicationValidationError) as caught:
            service.validate_workflow({"id": "not valid"})
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(caught.exception.code, "INVALID_IDENTIFIER")
        self.assertIn("details", caught.exception.to_dict())

    def test_update_and_delete_missing_workflow(self) -> None:
        service, _workflows, _runs, _outbox = make_service()
        with self.assertRaises(NotFoundError):
            service.update_workflow("missing", workflow_payload("missing"))
        with self.assertRaises(NotFoundError):
            service.delete_workflow("missing")

    def test_update_conflict_on_stale_version(self) -> None:
        service, _workflows, _runs, _outbox = make_service()
        service.create_workflow(workflow_payload())
        with self.assertRaises(ConflictError) as caught:
            service.update_workflow(
                "orders",
                workflow_payload(version="2"),
                expected_version=99,
            )
        self.assertEqual(caught.exception.code, "VERSION_CONFLICT")

    def test_run_saves_run_and_outbox_event(self) -> None:
        service, _workflows, runs, outbox = make_service()
        service.create_workflow(workflow_payload())
        run = service.run_workflow("orders", {"name": "Ada"}, run_id="run-1")
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.outputs["prepare"]["received"], "Ada")
        self.assertEqual(runs.get("run-1").run_id, "run-1")
        events = outbox.list()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "run.succeeded")
        self.assertEqual(events[0].payload["run_id"], "run-1")

    def test_run_duplicate_id_conflicts(self) -> None:
        service, _workflows, _runs, _outbox = make_service()
        service.create_workflow(workflow_payload())
        service.run_workflow("orders", run_id="same-run")
        with self.assertRaises(ConflictError) as caught:
            service.run_workflow("orders", run_id="same-run")
        self.assertEqual(caught.exception.code, "RUN_ALREADY_EXISTS")

    def test_list_runs_filters_and_paginates(self) -> None:
        service, _workflows, _runs, _outbox = make_service()
        service.create_workflow(workflow_payload("orders"))
        service.create_workflow(workflow_payload("other"))
        service.run_workflow("orders", run_id="run-a")
        service.run_workflow("orders", run_id="run-b")
        service.run_workflow("other", run_id="run-c")
        page = service.list_runs(workflow_id="orders", limit=1, offset=0)
        self.assertEqual(page.total, 2)
        self.assertEqual(len(page), 1)
        self.assertTrue(page.has_more)
        filtered = service.list_runs(status="succeeded", limit=10)
        self.assertEqual(filtered.total, 3)

    def test_run_rejects_non_mapping_inputs(self) -> None:
        service, _workflows, _runs, _outbox = make_service()
        service.create_workflow(workflow_payload())
        with self.assertRaises(ApplicationValidationError):
            service.run_workflow("orders", inputs=["not", "a", "mapping"])  # type: ignore[arg-type]

    def test_sqlite_store_integration_persists_run_and_outbox(self) -> None:
        registry = register_builtin_nodes(HandlerRegistry())
        runner = WorkflowRunner(registry)
        with SQLiteStore(":memory:") as store:
            service = WorkflowService(store, runner, registry)
            service.create_workflow(workflow_payload("sqlite-flow"))
            run = service.run_workflow(
                "sqlite-flow",
                {"name": "Lin"},
                run_id="sqlite-run",
            )
            self.assertEqual(run.status, RunStatus.SUCCEEDED)
            self.assertEqual(store.runs.get("sqlite-run").run_id, "sqlite-run")
            events = store.outbox.list()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload["run_id"], "sqlite-run")


class WSGIApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service, self.workflows, self.runs, self.outbox = make_service()
        self.app = create_wsgi_app(self.service)

    def test_health_is_public(self) -> None:
        application = create_wsgi_app(self.service, api_key="secret")
        status, _headers, body = invoke_wsgi(application, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(response_json(body)["status"], "ok")

    def test_auth_required_and_accepts_x_api_key(self) -> None:
        application = create_wsgi_app(self.service, api_key="secret")
        status, _headers, body = invoke_wsgi(application, "GET", "/api/v1/workflows")
        self.assertEqual(status, 401)
        self.assertEqual(response_json(body)["error"]["code"], "UNAUTHORIZED")
        status, _headers, _body = invoke_wsgi(
            application,
            "GET",
            "/api/v1/workflows",
            headers={"X-API-Key": "secret"},
        )
        self.assertEqual(status, 200)

    def test_auth_accepts_bearer_token(self) -> None:
        application = create_wsgi_app(self.service, api_key="secret")
        status, _headers, _body = invoke_wsgi(
            application,
            "GET",
            "/api/v1/nodes",
            headers={"Authorization": "Bearer secret"},
        )
        self.assertEqual(status, 200)

    def test_auth_error_never_echoes_keys(self) -> None:
        application = create_wsgi_app(self.service, api_key="real-secret")
        status, _headers, body = invoke_wsgi(
            application,
            "GET",
            "/api/v1/workflows",
            headers={"X-API-Key": "wrong-secret"},
        )
        text = body.decode("utf-8")
        self.assertEqual(status, 401)
        self.assertNotIn("real-secret", text)
        self.assertNotIn("wrong-secret", text)

    def test_auth_can_be_disabled(self) -> None:
        status, _headers, _body = invoke_wsgi(self.app, "GET", "/api/v1/workflows")
        self.assertEqual(status, 200)

    def test_nodes_catalog(self) -> None:
        status, _headers, body = invoke_wsgi(self.app, "GET", "/api/v1/nodes")
        payload = response_json(body)
        self.assertEqual(status, 200)
        self.assertGreater(payload["total"], 0)
        keys = {item["key"] for item in payload["items"]}
        self.assertIn("trigger.manual", keys)

    def test_workflow_crud_round_trip(self) -> None:
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows",
            body=workflow_payload("orders"),
        )
        self.assertEqual(status, 201)
        self.assertEqual(response_json(body)["id"], "orders")

        status, _headers, body = invoke_wsgi(self.app, "GET", "/api/v1/workflows/orders")
        self.assertEqual(status, 200)
        self.assertEqual(response_json(body)["version"], "1")

        update = workflow_payload("orders", version="2")
        update.pop("id")
        status, _headers, body = invoke_wsgi(
            self.app,
            "PUT",
            "/api/v1/workflows/orders",
            body=update,
        )
        self.assertEqual(status, 200)
        self.assertEqual(response_json(body)["version"], "2")

        status, _headers, body = invoke_wsgi(
            self.app,
            "DELETE",
            "/api/v1/workflows/orders",
        )
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")

    def test_workflow_create_conflict(self) -> None:
        invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows",
            body=workflow_payload("orders"),
        )
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows",
            body=workflow_payload("orders"),
        )
        payload = response_json(body)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "WORKFLOW_ALREADY_EXISTS")

    def test_workflow_not_found_error_format(self) -> None:
        status, _headers, body = invoke_wsgi(self.app, "GET", "/api/v1/workflows/missing")
        payload = response_json(body)
        self.assertEqual(status, 404)
        self.assertEqual(set(payload), {"error"})
        self.assertEqual(payload["error"]["code"], "NOT_FOUND")
        self.assertEqual(payload["error"]["details"]["id"], "missing")

    def test_workflow_validation_error_format(self) -> None:
        payload = workflow_payload("invalid")
        payload["edges"] = [{"source": "start", "target": "missing"}]
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows",
            body=payload,
        )
        error = response_json(body)["error"]
        self.assertEqual(status, 422)
        self.assertEqual(error["code"], "EDGE_REFERENCE_NOT_FOUND")
        self.assertIn("details", error)

    def test_malformed_json_returns_400(self) -> None:
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows",
            raw_body=b'{"id":',
        )
        error = response_json(body)["error"]
        self.assertEqual(status, 400)
        self.assertEqual(error["code"], "INVALID_JSON")

    def test_non_object_json_returns_422(self) -> None:
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows",
            raw_body=b"[]",
        )
        self.assertEqual(status, 422)
        self.assertEqual(response_json(body)["error"]["code"], "VALIDATION_ERROR")

    def test_request_body_size_limit(self) -> None:
        application = create_wsgi_app(self.service, max_body_bytes=32)
        status, _headers, body = invoke_wsgi(
            application,
            "POST",
            "/api/v1/workflows",
            raw_body=b"{" + b" " * 64 + b"}",
        )
        self.assertEqual(status, 413)
        self.assertEqual(response_json(body)["error"]["code"], "PAYLOAD_TOO_LARGE")

    def test_workflow_list_pagination(self) -> None:
        for workflow_id in ("alpha", "beta", "gamma"):
            invoke_wsgi(
                self.app,
                "POST",
                "/api/v1/workflows",
                body=workflow_payload(workflow_id),
            )
        status, _headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/workflows",
            query_string="limit=2&offset=0",
        )
        payload = response_json(body)
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in payload["items"]], ["alpha", "beta"])
        self.assertEqual(payload["total"], 3)
        self.assertTrue(payload["has_more"])

    def test_trigger_run_and_fetch_run(self) -> None:
        invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows",
            body=workflow_payload("orders"),
        )
        status, _headers, body = invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows/orders/runs",
            body={"inputs": {"name": "Ada"}, "run_id": "run-api"},
        )
        run_payload = response_json(body)
        self.assertEqual(status, 201)
        self.assertEqual(run_payload["status"], "succeeded")
        self.assertEqual(
            run_payload["node_runs"]["prepare"]["output"]["received"],
            "Ada",
        )

        status, _headers, body = invoke_wsgi(self.app, "GET", "/api/v1/runs/run-api")
        self.assertEqual(status, 200)
        self.assertEqual(response_json(body)["run_id"], "run-api")
        self.assertEqual(self.outbox.count(), 1)

    def test_list_runs_filters_and_paginates(self) -> None:
        invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows",
            body=workflow_payload("orders"),
        )
        for run_id in ("run-a", "run-b"):
            invoke_wsgi(
                self.app,
                "POST",
                "/api/v1/workflows/orders/runs",
                body={"run_id": run_id},
            )
        status, _headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/runs",
            query_string="workflow_id=orders&status=succeeded&limit=1&offset=0",
        )
        payload = response_json(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["total"], 2)
        self.assertEqual(len(payload["items"]), 1)
        self.assertTrue(payload["has_more"])

    def test_invalid_query_parameters_return_422(self) -> None:
        status, _headers, body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/workflows",
            query_string="limit=not-an-int",
        )
        self.assertEqual(status, 422)
        self.assertEqual(response_json(body)["error"]["code"], "VALIDATION_ERROR")
        status, _headers, _body = invoke_wsgi(
            self.app,
            "GET",
            "/api/v1/runs",
            query_string="started_after=not-a-time",
        )
        self.assertEqual(status, 422)

    def test_put_id_mismatch_and_stale_if_match(self) -> None:
        invoke_wsgi(
            self.app,
            "POST",
            "/api/v1/workflows",
            body=workflow_payload("orders"),
        )
        status, _headers, body = invoke_wsgi(
            self.app,
            "PUT",
            "/api/v1/workflows/orders",
            body=workflow_payload("other"),
        )
        self.assertEqual(status, 422)
        self.assertEqual(response_json(body)["error"]["code"], "VALIDATION_ERROR")
        status, _headers, body = invoke_wsgi(
            self.app,
            "PUT",
            "/api/v1/workflows/orders",
            body=workflow_payload("orders", version="2"),
            headers={"If-Match": '"99"'},
        )
        self.assertEqual(status, 409)
        self.assertEqual(response_json(body)["error"]["code"], "VERSION_CONFLICT")

    def test_method_not_allowed_and_unknown_route(self) -> None:
        status, headers, body = invoke_wsgi(self.app, "POST", "/health")
        self.assertEqual(status, 405)
        self.assertEqual(headers["allow"], "GET")
        self.assertEqual(response_json(body)["error"]["code"], "METHOD_NOT_ALLOWED")
        status, _headers, body = invoke_wsgi(self.app, "GET", "/api/v1/unknown")
        self.assertEqual(status, 404)
        self.assertEqual(response_json(body)["error"]["code"], "ROUTE_NOT_FOUND")


class CliTests(unittest.TestCase):
    def _write_workflow(self, directory: str, payload: Any) -> str:
        path = Path(directory) / "workflow.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def _invoke_cli(self, args: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = cli_main(args)
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def test_validate_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_workflow(directory, workflow_payload("cli-valid"))
            exit_code, stdout, _stderr = self._invoke_cli(["validate", path])
        payload = json.loads(stdout)
        self.assertEqual(exit_code, 0)
        self.assertTrue(payload["valid"])
        self.assertEqual(payload["workflow_id"], "cli-valid")

    def test_validate_invalid_json_returns_2(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broken.json"
            path.write_text("{broken", encoding="utf-8")
            exit_code, stdout, stderr = self._invoke_cli(["validate", str(path)])
        self.assertEqual(exit_code, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(json.loads(stderr)["error"]["code"], "CLI_INPUT_ERROR")

    def test_validate_cycle_returns_2(self) -> None:
        payload = {
            "id": "cycle",
            "nodes": [
                {"id": "one", "type": "trigger", "config": {"kind": "manual"}},
                {"id": "two", "type": "action", "config": {"kind": "set_fields", "fields": {}}},
            ],
            "edges": [
                {"source": "one", "target": "two"},
                {"source": "two", "target": "one"},
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_workflow(directory, payload)
            exit_code, _stdout, stderr = self._invoke_cli(["validate", path])
        self.assertEqual(exit_code, 2)
        self.assertEqual(json.loads(stderr)["error"]["code"], "CYCLE_DETECTED")

    def test_run_success_with_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_workflow(directory, workflow_payload("cli-run"))
            exit_code, stdout, _stderr = self._invoke_cli(
                ["run", path, "--input", '{"name": "Grace"}']
            )
        payload = json.loads(stdout)
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(
            payload["node_runs"]["prepare"]["output"]["received"],
            "Grace",
        )

    def test_run_failed_workflow_returns_1(self) -> None:
        payload = {
            "id": "cli-fail",
            "nodes": [
                {"id": "start", "type": "trigger", "config": {"kind": "manual"}},
                {
                    "id": "broken",
                    "type": "action",
                    "config": {
                        "kind": "set_fields",
                        "fields": {"value": {"path": "missing"}},
                    },
                },
            ],
            "edges": [{"source": "start", "target": "broken"}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_workflow(directory, payload)
            exit_code, stdout, _stderr = self._invoke_cli(["run", path])
        result = json.loads(stdout)
        self.assertEqual(exit_code, 1)
        self.assertEqual(result["status"], "failed")

    def test_run_invalid_input_returns_2(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_workflow(directory, workflow_payload("cli-input"))
            exit_code, stdout, stderr = self._invoke_cli(
                ["run", path, "--input", "not-json"]
            )
        self.assertEqual(exit_code, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(json.loads(stderr)["error"]["code"], "CLI_INPUT_ERROR")

    def test_nodes_command(self) -> None:
        exit_code, stdout, _stderr = self._invoke_cli(["nodes"])
        payload = json.loads(stdout)
        self.assertEqual(exit_code, 0)
        self.assertGreater(payload["total"], 0)

    def test_serve_invalid_port_env_returns_2(self) -> None:
        with patch.dict(os.environ, {"FLOWFORGE_PORT": "invalid"}, clear=False):
            exit_code, stdout, stderr = self._invoke_cli(["serve"])
        self.assertEqual(exit_code, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(json.loads(stderr)["error"]["code"], "CLI_INPUT_ERROR")


if __name__ == "__main__":
    unittest.main()
