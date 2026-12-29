"""Tests for plugin node specs, adaptation, and atomic catalog registration."""

from __future__ import annotations

import unittest
from collections.abc import Mapping
from typing import Any

from flowforge import (
    ExecutionContext,
    NodeDefinition,
    WorkflowDefinition,
)
from flowforge.plugins import (
    AdaptedPluginNode,
    PluginConflictError,
    PluginError,
    PluginIncompatibleError,
    PluginManifest,
    PluginNodeCatalog,
    PluginNodeError,
    PluginNodeSpec,
    PluginNotFoundError,
    PluginRegistry,
    adapt_plugin_nodes,
    register_plugin_nodes,
)


def make_manifest(name: str = "demo-plugin", **overrides: Any) -> PluginManifest:
    values: dict[str, Any] = {
        "name": name,
        "version": "1.0.0",
        "api_version": "1.0",
        "description": "Example plugin",
        "author": "FlowForge",
        "entry_point": "demo_plugin:manifest",
        "capabilities": frozenset(),
        "min_flowforge_version": "0.6.0",
    }
    values.update(overrides)
    return PluginManifest(**values)


def make_spec(
    node_type: str = "demo-plugin.echo",
    *,
    handler: Any = None,
    schema: Mapping[str, Any] | None = None,
    display_name: str = "Echo",
    description: str = "Return parameters",
) -> PluginNodeSpec:
    if handler is None:
        handler = lambda context: dict(context.config)
    if schema is None:
        schema = {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "count": {"type": "integer"},
            },
            "required": ["message"],
        }
    return PluginNodeSpec(
        node_type=node_type,
        display_name=display_name,
        description=description,
        parameters_schema=schema,
        handler=handler,
    )


def make_context(
    node_type: str,
    config: Mapping[str, Any],
) -> ExecutionContext:
    node = NodeDefinition(id="node", type="action", config=dict(config))
    workflow = WorkflowDefinition(id="test-flow", nodes=(node,))
    return ExecutionContext(
        run_id="run-1",
        workflow=workflow,
        node=node,
        idempotency_key="test-flow:run-1:node",
    )


class PluginNodeSpecTests(unittest.TestCase):
    def test_spec_accepts_valid_namespaced_node_type_and_schema(self) -> None:
        spec = make_spec("demo-plugin.echo", schema={
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
        })

        self.assertEqual(spec.node_type, "demo-plugin.echo")
        self.assertEqual(spec.display_name, "Echo")
        self.assertEqual(spec.parameters_schema["type"], "object")
        self.assertEqual(spec.parameters_schema["required"], ["message"])

    def test_spec_rejects_malformed_node_types(self) -> None:
        invalid_types = [
            "echo",
            "demo-plugin",
            ".echo",
            "demo-plugin.",
            "Demo-Plugin.echo",
            "demo_plugin.echo",
            "demo-plugin.Echo",
            "demo-plugin.echo-node",
            "demo-plugin.echo.node",
            "demo-plugin.123",
        ]
        for node_type in invalid_types:
            with self.subTest(node_type=node_type):
                with self.assertRaises(PluginNodeError) as caught:
                    make_spec(node_type)
                self.assertIsInstance(caught.exception, PluginError)
                self.assertEqual(caught.exception.field, "node_type")
                self.assertEqual(caught.exception.details["field"], "node_type")

    def test_spec_rejects_invalid_metadata_and_non_callable_handler(self) -> None:
        invalid_cases = [
            ("empty display name", {"display_name": "   "}, "display_name"),
            ("non-string display name", {"display_name": 1}, "display_name"),
            ("non-string description", {"description": None}, "description"),
            ("non-callable handler", {"handler": "not-callable"}, "handler"),
        ]
        for label, overrides, field_name in invalid_cases:
            with self.subTest(label=label):
                with self.assertRaises(PluginNodeError) as caught:
                    make_spec(**overrides)
                self.assertEqual(caught.exception.field, field_name)

    def test_spec_rejects_invalid_parameters_schema_shapes(self) -> None:
        valid_properties = {"message": {"type": "string"}}
        invalid_schemas: list[tuple[str, Any, str]] = [
            ("non-mapping", [], "parameters_schema"),
            ("wrong_type", {"type": "array", "properties": {}}, "parameters_schema.type"),
            ("missing_type", {"properties": {}}, "parameters_schema.type"),
            (
                "non-mapping_properties",
                {"type": "object", "properties": []},
                "parameters_schema.properties",
            ),
            (
                "non-mapping_property_schema",
                {"type": "object", "properties": {"message": "string"}},
                "parameters_schema.properties.message",
            ),
            (
                "required_not_list",
                {"type": "object", "properties": valid_properties, "required": ("message",)},
                "parameters_schema.required",
            ),
            (
                "required_unknown_property",
                {"type": "object", "properties": valid_properties, "required": ["missing"]},
                "parameters_schema.required",
            ),
            (
                "required_non_string",
                {"type": "object", "properties": valid_properties, "required": [1]},
                "parameters_schema.required",
            ),
        ]
        for label, schema, field_name in invalid_schemas:
            with self.subTest(label=label):
                with self.assertRaises(PluginNodeError) as caught:
                    make_spec(schema=schema)
                self.assertEqual(caught.exception.field, field_name)
                self.assertEqual(caught.exception.reason, caught.exception.details["reason"])


class PluginNodeAdapterTests(unittest.TestCase):
    def test_adapter_returns_engine_compatible_handlers_and_metadata(self) -> None:
        manifest = make_manifest()
        specs = [
            make_spec("demo-plugin.echo"),
            make_spec(
                "demo-plugin.ping",
                handler=lambda context, params: {"pong": params["message"]},
            ),
            make_spec(
                "demo-plugin.ping_params",
                handler=lambda params: {"pong": params["message"]},
            ),
            make_spec(
                "demo-plugin.ping_context",
                handler=lambda context: {"run_id": context.run_id},
            ),
        ]

        adapted = adapt_plugin_nodes(manifest, specs)

        self.assertEqual(
            [entry.node_type for entry in adapted],
            [
                "demo-plugin.echo",
                "demo-plugin.ping",
                "demo-plugin.ping_params",
                "demo-plugin.ping_context",
            ],
        )
        for entry in adapted:
            self.assertIsInstance(entry, AdaptedPluginNode)
            self.assertTrue(callable(entry.handler))
            self.assertEqual(entry.display_name, "Echo")
            self.assertEqual(entry.to_dict()["node_type"], entry.node_type)
            self.assertNotIn("handler", entry.to_dict())

        context = make_context("action", {"message": "hello"})
        self.assertEqual(adapted[0].handler(context), {"message": "hello"})
        self.assertEqual(adapted[1].handler(context), {"pong": "hello"})
        self.assertEqual(adapted[2].handler(context), {"pong": "hello"})
        self.assertEqual(adapted[3].handler(context), {"run_id": "run-1"})

    def test_adapter_rejects_specs_from_another_plugin_namespace(self) -> None:
        with self.assertRaises(PluginNodeError) as caught:
            adapt_plugin_nodes(
                make_manifest("demo-plugin"),
                [make_spec("other-plugin.echo")],
            )
        self.assertEqual(caught.exception.field, "node_type")
        self.assertEqual(caught.exception.reason, "namespace_mismatch")

    def test_adapter_rejects_duplicate_node_types_within_one_batch(self) -> None:
        manifest = make_manifest()
        with self.assertRaises(PluginConflictError) as caught:
            adapt_plugin_nodes(manifest, [make_spec(), make_spec()])
        self.assertEqual(caught.exception.details["node_type"], "demo-plugin.echo")

    def test_handler_validates_required_parameters_and_types(self) -> None:
        entry = adapt_plugin_nodes(make_manifest(), [make_spec()])[0]

        with self.assertRaises(PluginNodeError) as missing:
            entry.handler(make_context("action", {}))
        self.assertEqual(missing.exception.field, "message")
        self.assertEqual(missing.exception.reason, "missing_required_parameter")
        self.assertEqual(missing.exception.details["field"], "message")

        with self.assertRaises(PluginNodeError) as wrong_type:
            entry.handler(make_context("action", {"message": "ok", "count": "3"}))
        self.assertEqual(wrong_type.exception.field, "count")
        self.assertEqual(wrong_type.exception.reason, "type_mismatch")
        self.assertEqual(wrong_type.exception.details["expected"], "integer")
        self.assertEqual(wrong_type.exception.details["value_type"], "str")

    def test_handler_wraps_exceptions_and_preserves_cause(self) -> None:
        def failing_handler(context: ExecutionContext) -> dict[str, Any]:
            raise RuntimeError("boom")

        entry = adapt_plugin_nodes(
            make_manifest(),
            [make_spec(handler=failing_handler)],
        )[0]

        with self.assertRaises(PluginNodeError) as caught:
            entry.handler(make_context("action", {"message": "ok"}))
        self.assertIsInstance(caught.exception.__cause__, RuntimeError)
        self.assertEqual(str(caught.exception.__cause__), "boom")
        self.assertEqual(caught.exception.details["exception_type"], "RuntimeError")

    def test_handler_accepts_dict_or_none_and_rejects_other_return_values(self) -> None:
        manifest = make_manifest()
        none_entry = adapt_plugin_nodes(
            manifest,
            [make_spec(handler=lambda context: None)],
        )[0]
        self.assertIsNone(none_entry.handler(make_context("action", {"message": "ok"})))

        bad_entry = adapt_plugin_nodes(
            manifest,
            [make_spec(handler=lambda context: ["not", "a", "dict"])],
        )[0]
        with self.assertRaises(PluginNodeError) as caught:
            bad_entry.handler(make_context("action", {"message": "ok"}))
        self.assertEqual(caught.exception.field, "return_value")
        self.assertEqual(caught.exception.reason, "invalid_return_type")
        self.assertEqual(caught.exception.details["value_type"], "list")


class PluginNodeRegistrationTests(unittest.TestCase):
    def _registered(
        self,
        name: str = "demo-plugin",
        *,
        enabled: bool = True,
        **manifest_overrides: Any,
    ) -> tuple[PluginRegistry, PluginManifest]:
        registry = PluginRegistry()
        manifest = registry.register(make_manifest(name, **manifest_overrides))
        if not enabled:
            registry.disable(name)
        return registry, manifest

    def test_register_plugin_nodes_registers_and_lists_entries(self) -> None:
        registry, manifest = self._registered()
        catalog = PluginNodeCatalog()
        specs = [
            make_spec("demo-plugin.echo"),
            make_spec("demo-plugin.upper", handler=lambda context: {
                "value": str(context.config["message"]).upper()
            }),
        ]

        entries = register_plugin_nodes(registry, catalog, manifest, specs)

        self.assertEqual([entry.node_type for entry in entries], [
            "demo-plugin.echo",
            "demo-plugin.upper",
        ])
        self.assertIn("demo-plugin.echo", catalog)
        self.assertEqual([entry.node_type for entry in catalog.list()], [
            "demo-plugin.echo",
            "demo-plugin.upper",
        ])
        self.assertIs(catalog.get("demo-plugin.echo"), entries[0])

    def test_register_plugin_nodes_rejects_disabled_plugin(self) -> None:
        registry, manifest = self._registered(enabled=False)
        catalog = PluginNodeCatalog()

        with self.assertRaises(PluginIncompatibleError) as caught:
            register_plugin_nodes(registry, catalog, manifest, [make_spec()])
        self.assertEqual(caught.exception.details["reason"], "plugin_disabled")
        self.assertEqual(len(catalog), 0)

    def test_register_plugin_nodes_rejects_unregistered_plugin(self) -> None:
        registry = PluginRegistry()
        manifest = make_manifest()
        catalog = PluginNodeCatalog()

        with self.assertRaises(PluginNotFoundError):
            register_plugin_nodes(registry, catalog, manifest, [make_spec()])
        self.assertEqual(len(catalog), 0)

    def test_register_plugin_nodes_rejects_incompatible_manifest(self) -> None:
        registry, manifest = self._registered(min_flowforge_version="9.0.0")
        catalog = PluginNodeCatalog()

        with self.assertRaises(PluginIncompatibleError) as caught:
            register_plugin_nodes(registry, catalog, manifest, [make_spec()])
        self.assertEqual(caught.exception.details["reason"], "incompatible_with_host")
        self.assertEqual(len(catalog), 0)

    def test_batch_registration_conflict_rolls_back_all_nodes(self) -> None:
        registry, manifest = self._registered()
        catalog = PluginNodeCatalog()
        register_plugin_nodes(registry, catalog, manifest, [make_spec()])

        batch = [
            make_spec("demo-plugin.fresh"),
            make_spec("demo-plugin.echo"),
        ]
        with self.assertRaises(PluginConflictError) as caught:
            register_plugin_nodes(registry, catalog, manifest, batch)

        self.assertEqual(caught.exception.details["node_type"], "demo-plugin.echo")
        self.assertEqual(
            [entry.node_type for entry in catalog.list()],
            ["demo-plugin.echo"],
        )
        self.assertFalse(catalog.contains("demo-plugin.fresh"))

    def test_mid_registration_failure_rolls_back_previously_added_nodes(self) -> None:
        class FailingCatalog(PluginNodeCatalog):
            def register(self, entry: AdaptedPluginNode) -> AdaptedPluginNode:
                if entry.node_type == "demo-plugin.second":
                    raise ValueError("simulated failure")
                return super().register(entry)

        registry, manifest = self._registered()
        catalog = FailingCatalog()
        specs = [
            make_spec("demo-plugin.first"),
            make_spec("demo-plugin.second"),
        ]

        with self.assertRaises(PluginConflictError):
            register_plugin_nodes(registry, catalog, manifest, specs)
        self.assertEqual(len(catalog), 0)


if __name__ == "__main__":
    unittest.main()
