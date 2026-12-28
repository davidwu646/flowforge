"""Standard-library tests for FlowForge built-in nodes."""

from __future__ import annotations

import unittest
from collections.abc import Mapping
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError
from email.message import Message

from flowforge import (
    EdgeDefinition,
    ExecutionContext,
    HandlerRegistry,
    HttpNetworkError,
    HttpRequestNode,
    HttpStatusError,
    NodeConfigError,
    NodeDefinition,
    NodeExecutionError,
    NodeResult,
    NodeType,
    RunStatus,
    UnsafeUrlError,
    UnknownNodeKindError,
    WorkflowDefinition,
    WorkflowRunner,
    csv_format,
    csv_parse,
    find_node_spec,
    for_each,
    http_request,
    if_condition,
    json_transform,
    manual_trigger,
    node_catalog,
    register_builtin_nodes,
    set_fields,
    validate_http_url,
)


def make_context(
    node_type: NodeType | str,
    config: Mapping[str, Any],
    *,
    inputs: Mapping[str, Any] | None = None,
    node_inputs: Mapping[str, Any] | None = None,
    node_outputs: Mapping[str, Any] | None = None,
) -> ExecutionContext:
    node = NodeDefinition(id="node", type=node_type, config=dict(config))
    workflow = WorkflowDefinition(id="test-flow", nodes=(node,))
    return ExecutionContext(
        run_id="run-1",
        workflow=workflow,
        inputs=inputs or {},
        node=node,
        node_inputs=node_inputs or {},
        node_outputs=node_outputs or {},
        idempotency_key="test-flow:run-1:node",
    )


class FakeResponse:
    def __init__(
        self,
        status: int,
        body: bytes = b"",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self.headers = dict(headers or {})
        self.closed = False

    def read(self, amt: int | None = None) -> bytes:
        return self._body if amt is None else self._body[:amt]

    def close(self) -> None:
        self.closed = True


class BuiltinRegistryAndCatalogTests(unittest.TestCase):
    def test_register_builtin_nodes_registers_all_kinds(self) -> None:
        registry = register_builtin_nodes(
            HandlerRegistry(),
            sleep_fn=lambda seconds: None,
        )
        self.assertIn(NodeType.TRIGGER, registry)
        self.assertIn(NodeType.ACTION, registry)
        self.assertIn(NodeType.CONDITION, registry)
        self.assertIn(NodeType.LOOP, registry)
        self.assertIn(NodeType.DELAY, registry)
        self.assertEqual(
            set(registry.registered_kinds[NodeType.ACTION]),
            {
                "set_fields",
                "transform",
                "json_transform",
                "csv_parse",
                "csv_format",
                "filter_rows",
                "sort_rows",
                "group_aggregate",
                "dedupe_rows",
                "http_request",
                "webhook_notify",
                "slack_notify",
                "chat_webhook",
                "file_read",
                "file_write",
                "file_list",
                "send_email",
                "sub_workflow",
            },
        )

    def test_kind_dispatch_is_backward_compatible_with_legacy_handlers(self) -> None:
        registry = HandlerRegistry()
        registry.register("action", lambda context: "legacy-action")
        registry.register_kind("action", "custom", lambda context: "custom-action")
        custom_node = NodeDefinition(
            id="custom",
            type="action",
            config={"kind": "custom"},
        )
        legacy_node = NodeDefinition(id="legacy", type="action")
        workflow = WorkflowDefinition(
            id="compat",
            nodes=(custom_node, legacy_node),
            edges=(EdgeDefinition(source="custom", target="legacy"),),
        )
        run = WorkflowRunner(registry).run(workflow)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.outputs["custom"], "custom-action")
        self.assertEqual(run.outputs["legacy"], "legacy-action")

    def test_unknown_or_missing_kind_is_structured_error(self) -> None:
        registry = register_builtin_nodes(
            HandlerRegistry(), sleep_fn=lambda seconds: None
        )
        missing = NodeDefinition(id="missing", type="action")
        with self.assertRaises(UnknownNodeKindError) as caught:
            registry.get_for_node(missing)
        self.assertEqual(caught.exception.code, "UNKNOWN_NODE_KIND")
        self.assertEqual(caught.exception.details["reason"], "missing_kind")

        unknown = NodeDefinition(
            id="unknown",
            type="action",
            config={"kind": "does_not_exist"},
        )
        with self.assertRaises(UnknownNodeKindError) as caught_unknown:
            registry.get_for_node(unknown)
        self.assertIn("set_fields", caught_unknown.exception.details["allowed_kinds"])

    def test_catalog_metadata_has_schema_and_json_serializable_entries(self) -> None:
        catalog = node_catalog()
        self.assertGreaterEqual(len(catalog), 10)
        keys = {spec.key for spec in catalog}
        self.assertIn("trigger.manual", keys)
        self.assertIn("action.http_request", keys)
        self.assertIn("condition.if", keys)
        for spec in catalog:
            entry = spec.to_dict()
            self.assertEqual(entry["key"], f"{spec.node_type.value}.{spec.kind}")
            self.assertTrue(entry["description"])
            self.assertEqual(entry["config_schema"]["type"], "object")
        self.assertIsNotNone(find_node_spec("action", "csv_parse"))
        self.assertIsNone(find_node_spec("action", "missing"))


class PrimitiveNodeTests(unittest.TestCase):
    def test_manual_trigger_passes_inputs_as_deep_copy(self) -> None:
        original = {"order": {"id": 1, "lines": [1, 2]}}
        context = make_context("trigger", {"kind": "manual"}, inputs=original)
        output = manual_trigger(context)
        output["order"]["lines"].append(3)
        self.assertEqual(original["order"]["lines"], [1, 2])
        self.assertEqual(output["order"]["id"], 1)

    def test_set_fields_supports_constants_templates_and_paths(self) -> None:
        context = make_context(
            "action",
            {
                "kind": "set_fields",
                "fields": {
                    "id": {"path": "order.id"},
                    "label": {"template": "{{inputs.prefix}}-{{node_inputs.order.id}}"},
                    "static": {"const": {"nested": [1, 2]}},
                    "missing": {"path": "order.absent", "default": "fallback"},
                },
            },
            inputs={"prefix": "ORD"},
            node_inputs={"order": {"id": 42}},
        )
        self.assertEqual(
            set_fields(context),
            {
                "id": 42,
                "label": "ORD-42",
                "static": {"nested": [1, 2]},
                "missing": "fallback",
            },
        )

    def test_set_fields_merge_mode_and_deep_copy_isolation(self) -> None:
        source = {"existing": {"items": [1]}, "replace": "old"}
        context = make_context(
            "action",
            {
                "kind": "transform",
                "mode": "merge",
                "source": {"existing": {"items": [1]}, "replace": "old"},
                "fields": {"new": {"const": {"items": [2]}}},
            },
            node_inputs={"upstream": source},
        )
        output = set_fields(context)
        output["new"]["items"].append(3)
        self.assertEqual(output["existing"], {"items": [1]})
        self.assertEqual(source["existing"]["items"], [1])

    def test_set_fields_rejects_bad_config_and_unresolved_paths(self) -> None:
        with self.assertRaises(NodeConfigError):
            set_fields(make_context("action", {"kind": "set_fields"}))
        with self.assertRaises(NodeExecutionError) as caught:
            set_fields(
                make_context(
                    "action",
                    {"kind": "set_fields", "fields": {"x": {"path": "a.b"}}},
                    node_inputs={"a": {"c": 1}},
                )
            )
        self.assertEqual(caught.exception.details["path"], "a.b")

    def test_json_transform_extracts_filters_and_renames_safely(self) -> None:
        context = make_context(
            "action",
            {
                "kind": "json_transform",
                "source": "{{inputs.payload}}",
                "extract": [
                    {"path": "user.id", "as": "id"},
                    {"path": "meta.tags.0", "as": "tags"},
                ],
                "filter": {"include": ["id", "tags"]},
                "rename": {"id": "user_id"},
            },
            inputs={"payload": {"user": {"id": 7}, "meta": {"tags": ["a"]}, "secret": "x"}},
        )
        self.assertEqual(
            json_transform(context),
            {"user_id": 7, "tags": "a"},
        )

    def test_json_transform_filters_rows_and_supports_output_projection(self) -> None:
        rows = {"items": [{"status": "ok", "n": 1}, {"status": "bad", "n": 2}]}
        context = make_context(
            "action",
            {
                "kind": "json_transform",
                "source": "{{inputs.rows}}",
                "extract": "items",
                "filter": [{"field": "status", "op": "eq", "value": "ok"}],
                "rename": {"status": "state"},
                "output": {"count": "0.n", "state": "0.state"},
            },
            inputs={"rows": rows},
        )
        self.assertEqual(json_transform(context), {"count": 1, "state": "ok"})

    def test_json_transform_rejects_unsafe_paths_without_eval(self) -> None:
        context = make_context(
            "action",
            {
                "kind": "json_transform",
                "source": {"x": 1},
                "extract": "__import__('os').system('echo bad')",
            },
        )
        with self.assertRaises(NodeConfigError):
            json_transform(context)


class CsvNodeTests(unittest.TestCase):
    def test_csv_parse_headers_type_inference_and_quotes(self) -> None:
        context = make_context(
            "action",
            {
                "kind": "csv_parse",
                "text": "name,count,active,note\nAlice,2,true,\"a,b\"\nBob,,false,plain\n",
                "infer_types": True,
            },
        )
        parsed = csv_parse(context)
        self.assertEqual(parsed["headers"], ["name", "count", "active", "note"])
        self.assertEqual(
            parsed["rows"],
            [
                {"name": "Alice", "count": 2, "active": True, "note": "a,b"},
                {"name": "Bob", "count": None, "active": False, "note": "plain"},
            ],
        )
        self.assertEqual(parsed["errors"], [])

    def test_csv_parse_custom_headers_and_bad_rows_skip_or_raise(self) -> None:
        common = {
            "kind": "csv_parse",
            "text": "1,2\n3,4,5\n",
            "has_header": False,
            "headers": ["a", "b"],
        }
        skipped = csv_parse(
            make_context("action", {**common, "on_error": "skip"})
        )
        self.assertEqual(skipped["rows"], [{"a": "1", "b": "2"}])
        self.assertEqual(skipped["errors"][0]["line"], 2)
        self.assertEqual(skipped["errors"][0]["reason"], "column_count_mismatch")

        with self.assertRaises(NodeExecutionError) as caught:
            csv_parse(make_context("action", {**common, "on_error": "raise"}))
        self.assertEqual(caught.exception.code, "NODE_EXECUTION_ERROR")

    def test_csv_parse_empty_input_and_duplicate_headers(self) -> None:
        empty = csv_parse(make_context("action", {"kind": "csv_parse", "text": ""}))
        self.assertEqual(empty, {"headers": [], "rows": [], "errors": []})
        with self.assertRaises(NodeConfigError):
            csv_parse(
                make_context("action", {"kind": "csv_parse", "text": "a,a\n1,2\n"})
            )

    def test_csv_format_objects_and_arrays_quotes_special_values(self) -> None:
        objects = csv_format(
            make_context(
                "action",
                {
                    "kind": "csv_format",
                    "rows": [{"name": "A,B", "enabled": True, "empty": None}],
                },
            )
        )
        self.assertEqual(objects, 'name,enabled,empty\n"A,B",true,\n')

        arrays = csv_format(
            make_context(
                "action",
                {
                    "kind": "csv_format",
                    "headers": ["id", "name"],
                    "rows": [[1, "Alice"]],
                    "include_header": False,
                },
            )
        )
        self.assertEqual(arrays, "1,Alice\n")

    def test_csv_format_validates_rows_and_delimiter(self) -> None:
        with self.assertRaises(NodeConfigError):
            csv_format(
                make_context(
                    "action",
                    {"kind": "csv_format", "rows": "not-a-list"},
                )
            )
        with self.assertRaises(NodeConfigError):
            csv_format(
                make_context(
                    "action",
                    {
                        "kind": "csv_format",
                        "rows": [[1, 2]],
                        "headers": ["only_one"],
                    },
                )
            )


class ConditionAndLoopNodeTests(unittest.TestCase):
    def test_if_node_comparison_operators(self) -> None:
        cases = [
            ({"field": "n", "operator": "eq", "value": 2}, True),
            ({"field": "n", "operator": "ne", "value": 3}, True),
            ({"field": "n", "operator": "gt", "value": 1}, True),
            ({"field": "n", "operator": "gte", "value": 2}, True),
            ({"field": "n", "operator": "lt", "value": 3}, True),
            ({"field": "n", "operator": "lte", "value": 2}, True),
            ({"field": "text", "operator": "contains", "value": "ell"}, True),
            ({"field": "missing", "operator": "exists"}, False),
            ({"field": "items", "operator": "contains", "value": 2}, True),
            ({"field": "text", "operator": "matches", "value": "^he.*o$"}, True),
        ]
        for check, expected in cases:
            with self.subTest(check=check):
                result = if_condition(
                    make_context(
                        "condition",
                        {
                            "kind": "if",
                            "skip_on_false": False,
                            **check,
                        },
                        node_inputs={
                            "src": {
                                "n": 2,
                                "text": "hello",
                                "items": [1, 2],
                            }
                        },
                    )
                )
                self.assertIsInstance(result, dict)
                self.assertIs(result["matched"], expected)

    def test_if_node_skips_false_branch_and_runner_propagates_skip(self) -> None:
        registry = register_builtin_nodes(
            HandlerRegistry(), sleep_fn=lambda seconds: None
        )
        workflow = WorkflowDefinition(
            id="branch-flow",
            nodes=(
                NodeDefinition(id="start", type="trigger", config={"kind": "manual"}),
                NodeDefinition(
                    id="check",
                    type="condition",
                    config={
                        "kind": "if",
                        "source": "{{node_inputs.start}}",
                        "field": "approved",
                        "operator": "eq",
                        "value": True,
                    },
                ),
                NodeDefinition(
                    id="after",
                    type="action",
                    config={"kind": "set_fields", "fields": {"done": True}},
                ),
            ),
            edges=(
                EdgeDefinition(source="start", target="check"),
                EdgeDefinition(source="check", target="after"),
            ),
        )
        run = WorkflowRunner(registry).run(workflow, {"approved": False})
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.node_runs["check"].status, RunStatus.SKIPPED)
        self.assertEqual(run.node_runs["check"].skip_reason, "condition_false")
        self.assertEqual(run.node_runs["after"].status, RunStatus.SKIPPED)
        self.assertEqual(run.node_runs["after"].skip_reason, "upstream_skipped")

    def test_if_node_true_outputs_branch_and_rejects_operator_injection(self) -> None:
        true_result = if_condition(
            make_context(
                "condition",
                {
                    "kind": "if",
                    "source": "{{inputs.data}}",
                    "checks": [
                        {"field": "a", "operator": "eq", "value": 1},
                        {"field": "b", "operator": "gt", "value": 2},
                    ],
                    "combine": "all",
                },
                inputs={"data": {"a": 1, "b": 3}},
            )
        )
        self.assertEqual(true_result["branch"], "true")
        self.assertEqual(true_result["results"], [True, True])

        with self.assertRaises(NodeConfigError):
            if_condition(
                make_context(
                    "condition",
                    {"kind": "if", "operator": "__import__('os')"},
                )
            )

    def test_for_each_maps_extracts_and_preserves_order(self) -> None:
        context = make_context(
            "loop",
            {
                "kind": "for_each",
                "items": "{{inputs.rows}}",
                "fields": {
                    "id": "user.id",
                    "name": {"path": "user.name"},
                    "label": "{{item.user.name}} (#{{item.id}})",
                    "constant": {"const": "x"},
                },
            },
            inputs={
                "rows": [
                    {"id": 2, "user": {"id": 10, "name": "B"}},
                    {"id": 1, "user": {"id": 20, "name": "A"}},
                ]
            },
        )
        result = for_each(context)
        self.assertEqual(result["count"], 2)
        self.assertEqual(
            result["results"],
            [
                {"id": 10, "name": "B", "label": "B (#2)", "constant": "x"},
                {"id": 20, "name": "A", "label": "A (#1)", "constant": "x"},
            ],
        )

    def test_for_each_accepts_direct_list_config_and_preserves_item_type(self) -> None:
        result = for_each(
            make_context(
                "loop",
                {
                    "kind": "for_each",
                    "items": [{"id": 1}, {"id": 2}],
                    "fields": {"whole": "{{item}}", "id": {"path": "id"}},
                },
            )
        )
        self.assertEqual(
            result["results"],
            [{"whole": {"id": 1}, "id": 1}, {"whole": {"id": 2}, "id": 2}],
        )

    def test_for_each_empty_input_limit_and_item_resolution(self) -> None:
        empty = for_each(
            make_context("loop", {"kind": "for_each", "items": "{{inputs.items}}"}, inputs={"items": []})
        )
        self.assertEqual(empty, {"results": [], "count": 0})

        with self.assertRaises(NodeExecutionError) as caught:
            for_each(
                make_context(
                    "loop",
                    {
                        "kind": "for_each",
                        "items": "{{inputs.items}}",
                        "max_items": 2,
                    },
                    inputs={"items": [1, 2, 3]},
                )
            )
        self.assertEqual(caught.exception.details["max_items"], 2)

        mapped = for_each(
            make_context(
                "loop",
                {
                    "kind": "for_each",
                    "items": "{{inputs.items}}",
                    "fields": {"val": "{{item}}"},
                },
                inputs={"items": ["a", "b"]},
            )
        )
        self.assertEqual(mapped["results"], [{"val": "a"}, {"val": "b"}])


class DelayNodeTests(unittest.TestCase):
    def test_wait_uses_injected_sleep_and_returns_waited_seconds(self) -> None:
        delays: list[float] = []
        registry = register_builtin_nodes(
            HandlerRegistry(),
            sleep_fn=delays.append,
        )
        workflow = WorkflowDefinition(
            id="delay-flow",
            nodes=(
                NodeDefinition(
                    id="pause",
                    type="delay",
                    config={"kind": "wait", "seconds": 1.5},
                ),
            ),
        )
        run = WorkflowRunner(registry).run(workflow)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(delays, [1.5])
        self.assertEqual(run.outputs["pause"], {"waited_seconds": 1.5})

    def test_wait_rejects_invalid_and_over_limit_seconds(self) -> None:
        delays: list[float] = []
        registry = register_builtin_nodes(
            HandlerRegistry(),
            sleep_fn=delays.append,
            delay_max_seconds=5.0,
        )
        for bad_value in (-1, 6.0, True, "1"):
            with self.subTest(value=bad_value):
                node = NodeDefinition(
                    id="pause",
                    type="delay",
                    config={"kind": "wait", "seconds": bad_value},
                )
                context = ExecutionContext(
                    run_id="r",
                    workflow=WorkflowDefinition(id="w", nodes=(node,)),
                    node=node,
                )
                with self.assertRaises(NodeConfigError):
                    registry.get_for_node(node)(context)
        self.assertEqual(delays, [])


class HttpRequestNodeTests(unittest.TestCase):
    def test_http_get_json_uses_injected_transport(self) -> None:
        requests: list[tuple[Any, float]] = []

        def transport(request: Any, timeout: float) -> FakeResponse:
            requests.append((request, timeout))
            return FakeResponse(
                200,
                b'{"order": {"id": 7}}',
                {"Content-Type": "application/json; charset=utf-8"},
            )

        registry = register_builtin_nodes(
            HandlerRegistry(),
            transport=transport,
            sleep_fn=lambda seconds: None,
        )
        workflow = WorkflowDefinition(
            id="http-flow",
            nodes=(
                NodeDefinition(
                    id="fetch",
                    type="action",
                    config={
                        "kind": "http_request",
                        "url": "https://api.example.com/orders/7",
                        "timeout": 2.5,
                        "response": "json",
                    },
                ),
            ),
        )
        run = WorkflowRunner(registry).run(workflow)
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        output = run.outputs["fetch"]
        self.assertTrue(output["ok"])
        self.assertEqual(output["status"], 200)
        self.assertEqual(output["body"], {"order": {"id": 7}})
        self.assertEqual(requests[0][1], 2.5)
        self.assertEqual(requests[0][0].get_method(), "GET")

    def test_http_post_encodes_json_body_and_headers(self) -> None:
        captured: dict[str, Any] = {}

        def transport(request: Any, timeout: float) -> FakeResponse:
            captured["method"] = request.get_method()
            captured["body"] = request.data
            captured["content_type"] = request.get_header("Content-type")
            captured["trace"] = request.get_header("X-trace")
            captured["timeout"] = timeout
            return FakeResponse(200, b"accepted", {"Content-Type": "text/plain"})

        node = HttpRequestNode(transport=transport)
        context = make_context(
            "action",
            {
                "kind": "http_request",
                "method": "post",
                "url": "https://api.example.com/orders",
                "headers": {"X-Trace": "trace-1"},
                "json_body": {"id": 9},
                "response": "text",
            },
        )
        output = node(context)
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["body"], b'{"id": 9}')
        self.assertEqual(captured["content_type"], "application/json")
        self.assertEqual(captured["trace"], "trace-1")
        self.assertEqual(output["body"], "accepted")

    def test_http_non_2xx_raises_structured_error_without_secrets(self) -> None:
        secret = "super-secret-token"
        node = HttpRequestNode(
            transport=lambda request, timeout: FakeResponse(
                401,
                b"denied",
                {"Content-Type": "text/plain", "Set-Cookie": "sid=secret"},
            )
        )
        context = make_context(
            "action",
            {
                "kind": "http_request",
                "url": "https://api.example.com/private?api_key=secret-value",
                "headers": {"Authorization": f"Bearer {secret}"},
            },
        )
        with self.assertRaises(HttpStatusError) as caught:
            node(context)
        details = caught.exception.details
        self.assertEqual(details["status"], 401)
        self.assertNotIn("secret-value", str(details))
        self.assertNotIn(secret, str(details))
        self.assertEqual(details["url"], "https://api.example.com/private")
        self.assertEqual(details["response_headers"]["set-cookie"], "[REDACTED]")

    def test_http_non_2xx_can_return_structured_result_when_not_raising(self) -> None:
        node = HttpRequestNode(
            transport=lambda request, timeout: FakeResponse(
                404,
                b"missing",
                {"Content-Type": "text/plain"},
            )
        )
        output = node(
            make_context(
                "action",
                {
                    "kind": "http_request",
                    "url": "https://api.example.com/missing",
                    "raise_for_status": False,
                },
            )
        )
        self.assertFalse(output["ok"])
        self.assertEqual(output["status"], 404)
        self.assertEqual(output["body"], "missing")

    def test_http_network_and_invalid_json_errors_are_structured(self) -> None:
        def failing_transport(request: Any, timeout: float) -> FakeResponse:
            raise TimeoutError("timed out")

        with self.assertRaises(HttpNetworkError) as caught:
            HttpRequestNode(transport=failing_transport)(
                make_context(
                    "action",
                    {"kind": "http_request", "url": "https://api.example.com/timeout"},
                )
            )
        self.assertTrue(caught.exception.details["timed_out"])
        self.assertEqual(caught.exception.details["reason"], "timeout")

        with self.assertRaises(NodeExecutionError):
            HttpRequestNode(
                transport=lambda request, timeout: FakeResponse(
                    200,
                    b"not-json",
                    {"Content-Type": "application/json"},
                )
            )(
                make_context(
                    "action",
                    {
                        "kind": "http_request",
                        "url": "https://api.example.com/data",
                        "response": "json",
                    },
                )
            )

    def test_http_validates_config_without_making_network_calls(self) -> None:
        node = HttpRequestNode()
        invalid_configs = [
            {"kind": "http_request", "url": "https://example.com", "method": "TRACE"},
            {"kind": "http_request", "url": "https://example.com", "timeout": 0},
            {"kind": "http_request", "url": "https://example.com", "timeout": 301},
            {"kind": "http_request", "url": "https://example.com", "response": "xml"},
            {
                "kind": "http_request",
                "url": "https://example.com",
                "headers": {"Bad Header": "x"},
            },
        ]
        for config in invalid_configs:
            with self.subTest(config=config):
                with self.assertRaises(NodeConfigError):
                    node(make_context("action", config))

    def test_http_ssrf_blocks_private_local_and_credentials_by_default(self) -> None:
        blocked_urls = [
            "http://127.0.0.1/admin",
            "http://10.0.0.1/",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]/",
            "http://localhost/",
            "http://service.local/",
            "http://intranet/",
            "ftp://example.com/file",
            "https://user:password@example.com/",
        ]
        for url in blocked_urls:
            with self.subTest(url=url):
                with self.assertRaises(UnsafeUrlError):
                    validate_http_url(url, allow_private=False, resolve_dns=False)

        allowed = validate_http_url(
            "http://127.0.0.1/health",
            allow_private=True,
            resolve_dns=False,
        )
        self.assertEqual(allowed.hostname, "127.0.0.1")
        public = validate_http_url(
            "https://93.184.216.34/path",
            allow_private=False,
            resolve_dns=False,
        )
        self.assertEqual(public.hostname, "93.184.216.34")

    def test_http_ssrf_rejects_hostname_resolving_to_private_address(self) -> None:
        fake_dns = [
            (2, 1, 6, "", ("10.20.30.40", 443)),
        ]
        with patch("flowforge.nodes.http_request.socket.getaddrinfo", return_value=fake_dns):
            with self.assertRaises(UnsafeUrlError) as caught:
                validate_http_url(
                    "https://rebind.example.com/path",
                    allow_private=False,
                    resolve_dns=True,
                )
        self.assertEqual(caught.exception.details["reason"], "private_address")

    def test_http_allow_private_override_and_secret_url_stripping(self) -> None:
        captured_url = ""

        def transport(request: Any, timeout: float) -> FakeResponse:
            nonlocal captured_url
            captured_url = request.full_url
            return FakeResponse(200, b"ok", {"Content-Type": "text/plain"})

        node = HttpRequestNode(transport=transport, allow_private=True)
        output = node(
            make_context(
                "action",
                {
                    "kind": "http_request",
                    "url": "http://127.0.0.1:8080/test?token=abc",
                },
            )
        )
        self.assertEqual(output["body"], "ok")
        self.assertEqual(captured_url, "http://127.0.0.1:8080/test?token=abc")

    def test_http_injected_opener_is_supported(self) -> None:
        class FakeOpener:
            def __init__(self) -> None:
                self.called = False

            def open(self, request: Any, timeout: float) -> FakeResponse:
                self.called = True
                return FakeResponse(200, b"opened", {"Content-Type": "text/plain"})

        opener = FakeOpener()
        output = HttpRequestNode(opener=opener)(
            make_context(
                "action",
                {
                    "kind": "http_request",
                    "url": "https://example.com/open",
                    "allow_private": True,
                },
            )
        )
        self.assertEqual(output["body"], "opened")
        self.assertTrue(opener.called)

    def test_http_opener_http_error_becomes_structured_status_error(self) -> None:
        class ErrorOpener:
            def open(self, request: Any, timeout: float) -> FakeResponse:
                raise HTTPError(
                    request.full_url,
                    503,
                    "unavailable",
                    Message(),
                    None,
                )

        with self.assertRaises(HttpStatusError) as caught:
            HttpRequestNode(opener=ErrorOpener())(
                make_context(
                    "action",
                    {
                        "kind": "http_request",
                        "url": "https://example.com/status",
                    },
                )
            )
        self.assertEqual(caught.exception.details["status"], 503)


if __name__ == "__main__":
    unittest.main()
