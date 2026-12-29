"""Tests for the plugin author testing toolkit."""

from __future__ import annotations

import inspect
import unittest
from collections.abc import Callable
from typing import Any

import flowforge.plugins as plugins
from flowforge.plugins import (
    FakePluginContext,
    LogEntry,
    NodeRunResult,
    PluginManifest,
    PluginManifestError,
    PluginNodeSpec,
    PluginTestHarness,
    RecordedCall,
    assert_node_output,
    assert_node_raises,
    make_manifest,
    record_calls,
)


def make_spec(
    handler: Callable[..., Any],
    node_type: str = "demo-plugin.echo",
) -> PluginNodeSpec:
    """Create a valid node spec around a handler for harness tests."""

    return PluginNodeSpec(
        node_type=node_type,
        display_name="Echo",
        description="Echo input parameters",
        parameters_schema={"type": "object", "properties": {}},
        handler=handler,
    )


class ManifestFactoryTests(unittest.TestCase):
    def test_make_manifest_defaults_are_valid_and_compatible(self) -> None:
        manifest = make_manifest()

        self.assertIsInstance(manifest, PluginManifest)
        self.assertEqual(manifest.name, "demo-plugin")
        self.assertEqual(manifest.version, "1.0.0")
        self.assertEqual(manifest.api_version, "1.0")
        self.assertEqual(manifest.entry_point, "demo_plugin:manifest")
        self.assertEqual(manifest.capabilities, frozenset())
        self.assertEqual(manifest.min_flowforge_version, "0.6.0")
        self.assertTrue(manifest.is_compatible("0.6.0", "1.0"))

    def test_make_manifest_applies_overrides_and_normalizes_entry_point(self) -> None:
        manifest = make_manifest(
            "2fa-tool",
            "2.1.0",
            {"network", "scheduler"},
            api_version="2.0",
            description="Second factor helper",
            author="Security Team",
            min_flowforge_version=None,
        )

        self.assertEqual(manifest.name, "2fa-tool")
        self.assertEqual(manifest.version, "2.1.0")
        self.assertEqual(manifest.api_version, "2.0")
        self.assertEqual(manifest.capabilities, frozenset({"network", "scheduler"}))
        self.assertEqual(manifest.entry_point, "plugin_2fa_tool:manifest")
        self.assertEqual(manifest.description, "Second factor helper")
        self.assertEqual(manifest.author, "Security Team")
        self.assertIsNone(manifest.min_flowforge_version)

    def test_make_manifest_accepts_explicit_entry_point_and_validates_fields(self) -> None:
        manifest = make_manifest(
            "custom-plugin",
            entry_point="custom_plugin.plugin:create_manifest",
        )
        self.assertEqual(manifest.entry_point, "custom_plugin.plugin:create_manifest")

        with self.assertRaises(PluginManifestError):
            make_manifest("Invalid_Name")
        with self.assertRaises(PluginManifestError):
            make_manifest("plugin-with-unknown-capability", capabilities={"gpu"})


class FakePluginContextTests(unittest.TestCase):
    def test_context_supports_storage_methods_and_mapping_protocol(self) -> None:
        context = FakePluginContext({"seed": 1})

        context.set("answer", 42)
        context["extra"] = "value"

        self.assertEqual(context.get("seed"), 1)
        self.assertEqual(context["answer"], 42)
        self.assertIs(context.storage, context.data)
        self.assertIs(context.storage, context.kv)
        self.assertTrue(context.has("extra"))
        self.assertIn("seed", context)
        self.assertEqual(len(context), 3)
        self.assertEqual(set(context), {"seed", "answer", "extra"})
        self.assertEqual(context.get("missing", "fallback"), "fallback")

    def test_context_delete_clear_and_reset_behavior(self) -> None:
        context = FakePluginContext(storage={"a": 1, "b": 2})
        context.info("kept during clear")

        self.assertTrue(context.delete("a"))
        self.assertFalse(context.delete("missing"))
        self.assertNotIn("a", context)

        context.clear()
        self.assertEqual(dict(context), {})
        self.assertEqual(len(context.logs), 1)

        context.set("c", 3)
        context.error("reset me")
        context.reset()
        self.assertEqual(dict(context), {})
        self.assertEqual(context.logs, [])

    def test_context_collects_logs_with_attributes_and_mappings(self) -> None:
        context = FakePluginContext()

        entry = context.info("started")
        context.log("WARN", "careful")
        context.warning("low disk")
        context.error("boom")
        context.debug("detail")
        context.critical("fatal")
        context.warn("legacy warning")

        self.assertIsInstance(entry, LogEntry)
        self.assertEqual(entry.level, "info")
        self.assertEqual(entry.message, "started")
        self.assertEqual(entry["level"], "info")
        self.assertEqual(entry["message"], "started")
        self.assertEqual(entry, {"level": "info", "message": "started"})
        self.assertEqual(entry, ("info", "started"))
        self.assertEqual(
            context.logs,
            [
                ("info", "started"),
                {"level": "WARN", "message": "careful"},
                ("warning", "low disk"),
                {"level": "error", "message": "boom"},
                ("debug", "detail"),
                {"level": "critical", "message": "fatal"},
                ("warning", "legacy warning"),
            ],
        )

    def test_context_uses_injected_clock_and_now(self) -> None:
        ticks = iter([10.0, 25.5])
        context = FakePluginContext(clock=lambda: next(ticks))

        self.assertEqual(context.now(), 10.0)
        self.assertEqual(context.clock(), 25.5)

        class FixedClock:
            def now(self) -> str:
                return "2026-01-02T03:04:05Z"

        context_with_object_clock = FakePluginContext(clock=FixedClock())
        self.assertEqual(context_with_object_clock.now(), "2026-01-02T03:04:05Z")

        with self.assertRaises(TypeError):
            FakePluginContext(clock=123)  # type: ignore[arg-type]


class RecordCallsTests(unittest.TestCase):
    def test_record_calls_records_args_kwargs_count_and_reset(self) -> None:
        @record_calls
        def add(left: int, right: int = 1) -> int:
            return left + right

        self.assertEqual(add(2), 3)
        self.assertEqual(add(2, right=5), 7)
        self.assertEqual(add.call_count, 2)
        self.assertIs(add.calls, add.call_args_list)
        self.assertEqual(add.calls[0], ((2,), {}))
        self.assertEqual(add.calls[0].args, (2,))
        self.assertEqual(add.calls[1].kwargs, {"right": 5})
        self.assertIsInstance(add.last_call, RecordedCall)
        self.assertEqual(add.last_call, ((2,), {"right": 5}))

        add.reset()
        self.assertEqual(add.call_count, 0)
        self.assertEqual(add.calls, [])
        self.assertIsNone(add.last_call)

    def test_record_calls_preserves_metadata_and_records_failed_calls(self) -> None:
        def explode(payload: dict[str, Any]) -> None:
            """Raise to verify failed invocations are still recorded."""

            raise RuntimeError(f"bad payload: {payload}")

        recorded = record_calls(explode, [])

        self.assertEqual(recorded.__name__, "explode")
        self.assertEqual(recorded.__doc__, explode.__doc__)
        self.assertEqual(inspect.signature(recorded), inspect.signature(explode))
        with self.assertRaises(RuntimeError):
            recorded({"value": 1})

        self.assertEqual(recorded.call_count, 1)
        self.assertEqual(recorded.calls, [RecordedCall(({"value": 1},), {})])


class PluginTestHarnessTests(unittest.TestCase):
    def test_harness_runs_one_argument_handler_and_measures_duration(self) -> None:
        received: list[dict[str, Any]] = []

        def handler(params: dict[str, Any]) -> dict[str, Any]:
            received.append(params)
            return {"echo": params.get("message")}

        spec = make_spec(handler)
        result = PluginTestHarness(spec).run({"message": "hello"})

        self.assertIsInstance(result, NodeRunResult)
        self.assertTrue(result.ok)
        self.assertTrue(result.succeeded)
        self.assertIsNone(result.error)
        self.assertEqual(result.output, {"echo": "hello"})
        self.assertGreaterEqual(result.duration_ms, 0.0)
        self.assertEqual(received, [{"message": "hello"}])
        self.assertEqual(result.raise_for_error(), {"echo": "hello"})

    def test_harness_passes_context_to_two_argument_handler(self) -> None:
        def handler(params: dict[str, Any], context: FakePluginContext) -> dict[str, Any]:
            context.set("value", params["value"])
            context.info("processed")
            return {
                "stored": context.get("value"),
                "time": context.now(),
                "logs": len(context.logs),
            }

        context = FakePluginContext(clock=lambda: 7.5)
        spec = make_spec(handler)
        result = PluginTestHarness(spec, context).run({"value": 9})

        self.assertEqual(result.output, {"stored": 9, "time": 7.5, "logs": 1})
        self.assertEqual(context.logs, [{"level": "info", "message": "processed"}])

    def test_harness_adapts_keyword_context_and_recorded_handlers(self) -> None:
        def keyword_handler(
            params: dict[str, Any],
            *,
            context: FakePluginContext,
        ) -> str:
            context.set("key", params["key"])
            return context.get("key")

        keyword_result = PluginTestHarness(make_spec(keyword_handler)).run({"key": "ok"})
        self.assertEqual(keyword_result.output, "ok")

        @record_calls
        def one_argument(params: dict[str, Any]) -> str:
            return params["value"]

        @record_calls
        def two_arguments(
            params: dict[str, Any],
            context: FakePluginContext,
        ) -> str:
            context.info("two-argument call")
            return params["value"]

        one_spec = make_spec(one_argument, "demo-plugin.one")
        two_spec = make_spec(two_arguments, "demo-plugin.two")
        one_harness = PluginTestHarness(one_spec)
        two_harness = PluginTestHarness(two_spec)

        self.assertEqual(one_harness.run({"value": "one"}).output, "one")
        self.assertEqual(two_harness.run({"value": "two"}).output, "two")
        self.assertEqual(one_argument.calls[0].args, ({"value": "one"},))
        self.assertEqual(
            two_arguments.calls[0].args,
            ({"value": "two"}, two_harness.context),
        )
        self.assertEqual(two_harness.context.logs[0].message, "two-argument call")

    def test_harness_runs_handler_without_parameters_and_default_context(self) -> None:
        def handler(params: dict[str, Any]) -> list[str]:
            return sorted(params)

        result = PluginTestHarness(make_spec(handler)).run()
        self.assertEqual(result.output, [])

    def test_harness_captures_exception_without_raising(self) -> None:
        error = ValueError("bad input")

        def handler(params: dict[str, Any]) -> None:
            raise error

        result = PluginTestHarness(make_spec(handler)).run({})

        self.assertFalse(result.ok)
        self.assertIs(result.error, error)
        self.assertIsNone(result.output)
        self.assertGreaterEqual(result.duration_ms, 0.0)
        with self.assertRaises(ValueError) as caught:
            result.raise_for_error()
        self.assertIs(caught.exception, error)

    def test_harness_raise_on_error_reraises_original_exception(self) -> None:
        error = RuntimeError("handler failed")

        def handler(params: dict[str, Any]) -> None:
            raise error

        harness = PluginTestHarness(make_spec(handler), raise_on_error=True)
        with self.assertRaises(RuntimeError) as caught:
            harness.run({})
        self.assertIs(caught.exception, error)


class AssertionHelperTests(unittest.TestCase):
    def test_assert_node_output_matches_nested_subset_and_returns_output(self) -> None:
        output = {
            "status": "ok",
            "result": {"sum": 3, "details": {"a": 1}},
            "items": [{"id": 1, "extra": True}],
        }
        spec = make_spec(lambda params: output)

        returned = assert_node_output(
            spec,
            {},
            {
                "status": "ok",
                "result": {"sum": 3},
                "items": [{"id": 1}],
            },
        )

        self.assertIs(returned, output)

    def test_assert_node_output_reports_all_clear_mismatches(self) -> None:
        output = {
            "status": "ok",
            "stats": {"total": 5},
            "items": [1, 2],
            "meta": "text",
        }
        spec = make_spec(lambda params: output)

        with self.assertRaises(AssertionError) as caught:
            assert_node_output(
                spec,
                {},
                {
                    "missing": 1,
                    "stats": {"total": 6},
                    "items": [1],
                    "meta": {"kind": "text"},
                },
            )

        message = str(caught.exception)
        self.assertIn("output.missing: missing (expected 1)", message)
        self.assertIn("output.stats.total: expected 6, got 5", message)
        self.assertIn("output.items: expected length 1, got 2", message)
        self.assertIn("output.meta: expected mapping", message)

    def test_assert_node_output_supports_scalar_and_non_identifier_key_paths(self) -> None:
        scalar_spec = make_spec(lambda params: 42, "demo-plugin.scalar")
        self.assertEqual(assert_node_output(scalar_spec, {}, 42), 42)

        mapping_spec = make_spec(
            lambda params: {"dash-key": {"inner value": 1}},
            "demo-plugin.mapping",
        )
        with self.assertRaises(AssertionError) as caught:
            assert_node_output(
                mapping_spec,
                {},
                {"dash-key": {"inner value": 2}},
            )
        self.assertIn("output['dash-key']['inner value']: expected 2, got 1", str(caught.exception))

    def test_assert_node_output_reports_handler_exception_as_assertion_error(self) -> None:
        error = RuntimeError("handler blew up")

        def handler(params: dict[str, Any]) -> None:
            raise error

        with self.assertRaises(AssertionError) as caught:
            assert_node_output(make_spec(handler), {}, {"anything": True})

        self.assertIn("RuntimeError: handler blew up", str(caught.exception))
        self.assertIs(caught.exception.__cause__, error)

    def test_assert_node_raises_returns_matching_exception(self) -> None:
        error = ValueError("invalid parameter")

        def handler(params: dict[str, Any]) -> None:
            raise error

        caught = assert_node_raises(make_spec(handler), {"x": 1}, ValueError)
        self.assertIs(caught, error)

        caught_as_tuple = assert_node_raises(
            make_spec(handler, "demo-plugin.tuple"),
            {"x": 1},
            (KeyError, ValueError),
        )
        self.assertIs(caught_as_tuple, error)

    def test_assert_node_raises_rejects_missing_or_wrong_exception(self) -> None:
        success_spec = make_spec(lambda params: "ok", "demo-plugin.success")
        with self.assertRaises(AssertionError) as missing:
            assert_node_raises(success_spec, {}, ValueError)
        self.assertIn("did not raise", str(missing.exception))

        error = TypeError("wrong type")

        def failing_handler(params: dict[str, Any]) -> None:
            raise error

        with self.assertRaises(AssertionError) as wrong:
            assert_node_raises(
                make_spec(failing_handler, "demo-plugin.failure"),
                {},
                ValueError,
            )
        self.assertIn("expected ValueError", str(wrong.exception))
        self.assertIs(wrong.exception.__cause__, error)

    def test_testing_helpers_are_exported_from_plugins_package(self) -> None:
        names = (
            "CallRecordingWrapper",
            "FakePluginContext",
            "LogEntry",
            "NodeRunResult",
            "PluginTestHarness",
            "RecordedCall",
            "assert_node_output",
            "assert_node_raises",
            "make_manifest",
            "record_calls",
        )
        for name in names:
            with self.subTest(name=name):
                self.assertIn(name, plugins.__all__)
                self.assertTrue(hasattr(plugins, name))


if __name__ == "__main__":
    unittest.main()
