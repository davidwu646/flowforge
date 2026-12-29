"""Unit tests for the plugin extension-point hook bus."""

from __future__ import annotations

import threading
import time
import unittest
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from flowforge.plugins import (
    HookOutcome,
    HookResult,
    HookSubscription,
    PluginError,
    PluginHookBus,
    PluginHookNotDeclaredError,
)


class PluginHookBusDeclarationTests(unittest.TestCase):
    def test_declare_hook_lists_known_hooks_and_zero_counts(self) -> None:
        bus = PluginHookBus(strict=True)

        bus.declare_hook("before_run", "Runs before a workflow starts")
        bus.declare_hook("after_run", "Runs after a workflow finishes")
        bus.declare_hook("before_run", "Updated description is idempotent")

        self.assertTrue(bus.strict)
        self.assertEqual(bus.list_hooks(), ["before_run", "after_run"])
        self.assertEqual(bus.handler_count(), 0)
        self.assertEqual(bus.handler_count("before_run"), 0)

    def test_strict_mode_rejects_undeclared_register_and_emit(self) -> None:
        bus = PluginHookBus(strict=True)

        with self.assertRaises(PluginHookNotDeclaredError) as register_error:
            bus.register("missing", lambda payload: None, "plugin-a")
        self.assertIsInstance(register_error.exception, PluginError)
        self.assertIsInstance(register_error.exception, ValueError)
        self.assertEqual(register_error.exception.hook_name, "missing")
        self.assertEqual(register_error.exception.operation, "register")

        with self.assertRaises(PluginHookNotDeclaredError) as emit_error:
            bus.emit("missing", {})
        self.assertEqual(emit_error.exception.operation, "emit")

        with self.assertRaises(PluginHookNotDeclaredError) as first_error:
            bus.emit_first("missing", {})
        self.assertEqual(first_error.exception.operation, "emit_first")

    def test_strict_mode_allows_declared_hook_registration_and_emit(self) -> None:
        bus = PluginHookBus(strict=True)
        bus.declare_hook("work", "Declared hook")

        handle = bus.register(
            "work", lambda payload: payload.get("value"), "plugin-a"
        )
        results = bus.emit("work", {"value": 7})

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].value, 7)
        self.assertEqual(bus.handler_count("work"), 1)
        self.assertEqual(bus.unregister(handle), 1)

    def test_non_strict_mode_allows_undeclared_hooks(self) -> None:
        bus = PluginHookBus()

        handle = bus.register(
            "custom_hook", lambda payload: payload["value"], "plugin-a"
        )

        self.assertFalse(bus.strict)
        self.assertEqual(bus.list_hooks(), ["custom_hook"])
        results = bus.emit("custom_hook", {"value": 42})
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].value, 42)
        self.assertEqual(bus.unregister(handle), 1)
        self.assertEqual(bus.list_hooks(), [])

    def test_declare_hook_and_register_validate_arguments(self) -> None:
        bus = PluginHookBus()

        with self.assertRaises(TypeError):
            PluginHookBus(strict="yes")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            bus.declare_hook("hook", 123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            bus.declare_hook("   ")
        with self.assertRaises(TypeError):
            bus.register("hook", 123, "plugin")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            bus.register("hook", lambda payload: None, "plugin", priority=True)
        with self.assertRaises(TypeError):
            bus.register(
                "hook",
                lambda payload: None,
                "plugin",
                priority=1.5,  # type: ignore[arg-type]
            )
        with self.assertRaises(TypeError):
            bus.register(
                "hook",
                lambda payload: None,
                "plugin",
                once=1,  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            bus.register(" ", lambda payload: None, "plugin")
        with self.assertRaises(ValueError):
            bus.register("hook", lambda payload: None, " ")


class PluginHookBusUnregisterTests(unittest.TestCase):
    def test_unregister_handle_removes_only_the_exact_subscription(self) -> None:
        bus = PluginHookBus()
        calls: list[str] = []

        first = bus.register(
            "work", lambda payload: calls.append("first") or "first", "plugin-a"
        )
        second = bus.register(
            "work", lambda payload: calls.append("second") or "second", "plugin-a"
        )

        self.assertIsInstance(first, HookSubscription)
        self.assertEqual(bus.handler_count("work"), 2)
        self.assertEqual(bus.unregister(first), 1)
        self.assertEqual(bus.unregister(first), 0)
        self.assertEqual(bus.handler_count("work"), 1)

        results = bus.emit("work", {})
        self.assertEqual(calls, ["second"])
        self.assertEqual(results[0].plugin_name, "plugin-a")
        self.assertEqual(results[0].value, "second")
        self.assertEqual(bus.unregister(second), 1)
        self.assertEqual(bus.handler_count("work"), 0)

    def test_unregister_by_plugin_and_hook_supports_positional_and_keyword_forms(
        self,
    ) -> None:
        bus = PluginHookBus()
        bus.register("work", lambda payload: 1, "plugin-a")
        bus.register("work", lambda payload: 2, "plugin-a")
        bus.register("work", lambda payload: 3, "plugin-b")
        bus.register("other", lambda payload: 4, "plugin-b")

        self.assertEqual(bus.unregister("plugin-a", "work"), 2)
        self.assertEqual(bus.handler_count("work"), 1)
        self.assertEqual(bus.unregister(plugin_name="plugin-b", hook_name="work"), 1)
        self.assertEqual(bus.handler_count("work"), 0)
        self.assertEqual(bus.handler_count("other"), 1)
        self.assertEqual(bus.unregister("plugin-b", "missing"), 0)

        with self.assertRaises(TypeError):
            bus.unregister("plugin-b")
        with self.assertRaises(TypeError):
            bus.unregister()

    def test_unregister_plugin_removes_all_hooks_for_that_plugin(self) -> None:
        bus = PluginHookBus()
        bus.register("before", lambda payload: "a1", "plugin-a")
        bus.register("before", lambda payload: "b1", "plugin-b")
        bus.register("after", lambda payload: "a2", "plugin-a")
        bus.register("after", lambda payload: "b2", "plugin-b")

        self.assertEqual(bus.unregister_plugin("plugin-a"), 2)
        self.assertEqual(bus.handler_count(), 2)
        self.assertEqual(bus.handler_count("before"), 1)
        self.assertEqual(bus.handler_count("after"), 1)
        self.assertEqual(len(bus.emit("before", {})), 1)
        self.assertEqual(bus.emit("before", {})[0].plugin_name, "plugin-b")

        self.assertEqual(bus.unregister_plugin(plugin_name="plugin-b"), 2)
        self.assertEqual(bus.handler_count(), 0)
        with self.assertRaises(TypeError):
            bus.unregister_plugin()


class PluginHookBusEmitTests(unittest.TestCase):
    def test_emit_orders_by_priority_descending_then_registration_order(self) -> None:
        bus = PluginHookBus()
        bus.register("work", lambda payload: "low", "low", priority=0)
        bus.register("work", lambda payload: "high-1", "high-1", priority=10)
        bus.register("work", lambda payload: "high-2", "high-2", priority=10)
        bus.register("work", lambda payload: "negative", "negative", priority=-5)
        bus.register("work", lambda payload: "highest", "highest", priority=100)

        results = bus.emit("work", {})

        self.assertEqual(
            [result.value for result in results],
            ["highest", "high-1", "high-2", "low", "negative"],
        )
        self.assertEqual(
            [result.plugin_name for result in results],
            ["highest", "high-1", "high-2", "low", "negative"],
        )
        self.assertEqual([result.priority for result in results], [100, 10, 10, 0, -5])
        self.assertTrue(all(isinstance(result, HookResult) for result in results))
        self.assertTrue(
            all(result.outcome is HookOutcome.SUCCESS for result in results)
        )

    def test_emit_exposes_immutable_mapping_payload_to_handlers(self) -> None:
        bus = PluginHookBus()
        seen: list[tuple[int, tuple[int, ...]]] = []
        original: dict[str, Any] = {"count": 0, "nested": {"items": [1, 2]}}

        def mutating_handler(payload: Mapping[str, Any]) -> None:
            self.assertIsInstance(payload, MappingProxyType)
            with self.assertRaises(TypeError):
                payload["count"] = 99  # type: ignore[index]
            with self.assertRaises(TypeError):
                payload["nested"]["items"] = ()  # type: ignore[index]
            with self.assertRaises(AttributeError):
                payload["nested"]["items"].append(3)
            seen.append((payload["count"], payload["nested"]["items"]))

        def observing_handler(payload: Mapping[str, Any]) -> None:
            seen.append((payload["count"], payload["nested"]["items"]))

        bus.register("work", mutating_handler, "mutator")
        bus.register("work", observing_handler, "observer", priority=-1)

        results = bus.emit("work", original)

        self.assertEqual(seen, [(0, (1, 2)), (0, (1, 2))])
        self.assertEqual(original, {"count": 0, "nested": {"items": [1, 2]}})
        self.assertEqual(len(results), 2)

    def test_emit_isolates_handler_errors_and_records_plugin_details(self) -> None:
        bus = PluginHookBus()

        def failing_handler(payload: Mapping[str, Any]) -> None:
            raise ValueError("boom")

        bus.register("work", lambda payload: "first", "plugin-good-1", priority=10)
        bus.register("work", failing_handler, "plugin-bad", priority=5)
        bus.register("work", lambda payload: None, "plugin-none", priority=0)
        bus.register("work", lambda payload: "last", "plugin-good-2", priority=-1)

        results = bus.emit("work", {})

        self.assertEqual(len(results), 4)
        self.assertEqual(results[0].value, "first")
        self.assertTrue(results[0].ok)
        self.assertTrue(results[1].outcome is HookOutcome.ERROR)
        self.assertFalse(results[1].ok)
        self.assertEqual(results[1].plugin_name, "plugin-bad")
        self.assertIsNone(results[1].value)
        self.assertEqual(results[1].error_type, "ValueError")
        self.assertEqual(results[1].error_message, "boom")
        self.assertEqual(results[1].error, "boom")
        self.assertTrue(results[2].ok)
        self.assertIsNone(results[2].value)
        self.assertEqual(results[3].value, "last")

    def test_emit_rejects_non_mapping_payload(self) -> None:
        bus = PluginHookBus()
        bus.register("work", lambda payload: payload, "plugin-a")

        with self.assertRaises(TypeError):
            bus.emit("work", ["not", "a", "mapping"])  # type: ignore[arg-type]

    def test_emit_without_handlers_returns_empty_list(self) -> None:
        bus = PluginHookBus()
        bus.declare_hook("work", "No handlers")

        self.assertEqual(bus.emit("work", {}), [])


class PluginHookBusOnceTests(unittest.TestCase):
    def test_once_handler_runs_once_and_is_removed_after_emit(self) -> None:
        bus = PluginHookBus()
        once_calls = 0
        regular_calls = 0

        def once_handler(payload: Mapping[str, Any]) -> str:
            nonlocal once_calls
            once_calls += 1
            return "once"

        def regular_handler(payload: Mapping[str, Any]) -> str:
            nonlocal regular_calls
            regular_calls += 1
            return "regular"

        bus.register("work", once_handler, "plugin-once", once=True)
        bus.register("work", regular_handler, "plugin-regular")

        first_results = bus.emit("work", {})
        second_results = bus.emit("work", {})

        self.assertEqual(once_calls, 1)
        self.assertEqual(regular_calls, 2)
        self.assertEqual(len(first_results), 2)
        self.assertTrue(first_results[0].once)
        self.assertEqual(len(second_results), 1)
        self.assertFalse(second_results[0].once)
        self.assertEqual(bus.handler_count("work"), 1)

    def test_once_handler_is_removed_even_when_it_raises(self) -> None:
        bus = PluginHookBus()
        calls = 0

        def failing_once(payload: Mapping[str, Any]) -> None:
            nonlocal calls
            calls += 1
            raise RuntimeError("once failed")

        bus.register("work", failing_once, "plugin-bad", once=True)

        first_results = bus.emit("work", {})
        second_results = bus.emit("work", {})

        self.assertEqual(calls, 1)
        self.assertEqual(len(first_results), 1)
        self.assertEqual(first_results[0].outcome, HookOutcome.ERROR)
        self.assertEqual(first_results[0].error_type, "RuntimeError")
        self.assertEqual(second_results, [])
        self.assertEqual(bus.handler_count("work"), 0)

    def test_once_handler_is_claimed_only_once_under_concurrent_emits(self) -> None:
        bus = PluginHookBus()
        barrier = threading.Barrier(4)
        guard = threading.Lock()
        calls = 0
        errors: list[BaseException] = []

        def once_handler(payload: Mapping[str, Any]) -> str:
            nonlocal calls
            with guard:
                calls += 1
            time.sleep(0.01)
            return "claimed"

        bus.register("work", once_handler, "plugin-once", once=True)

        def worker() -> None:
            try:
                barrier.wait(timeout=5)
                bus.emit("work", {})
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        self.assertEqual(errors, [])
        self.assertEqual(calls, 1)
        self.assertEqual(bus.handler_count("work"), 0)

    def test_emit_uses_snapshot_and_allows_reentrant_registration(self) -> None:
        bus = PluginHookBus()
        calls: list[str] = []
        added = False
        handle_holder: list[HookSubscription] = []

        def late_handler(payload: Mapping[str, Any]) -> str:
            calls.append("late")
            return "late"

        def first_handler(payload: Mapping[str, Any]) -> str:
            nonlocal added
            calls.append("first")
            self.assertEqual(bus.unregister(handle_holder[0]), 1)
            if not added:
                added = True
                bus.register("work", late_handler, "plugin-late", priority=100)
            return "first"

        handle_holder.append(bus.register("work", first_handler, "plugin-first"))

        first_results = bus.emit("work", {})
        second_results = bus.emit("work", {})

        self.assertEqual(calls, ["first", "late"])
        self.assertEqual([result.value for result in first_results], ["first"])
        self.assertEqual([result.value for result in second_results], ["late"])

    def test_handler_can_reentrantly_emit_another_hook(self) -> None:
        bus = PluginHookBus()
        bus.register("inner", lambda payload: "inner-result", "plugin-inner")
        bus.register(
            "outer",
            lambda payload: bus.emit_first("inner", {}),
            "plugin-outer",
        )

        self.assertEqual(bus.emit_first("outer", {}), "inner-result")


class PluginHookBusEmitFirstTests(unittest.TestCase):
    def test_emit_first_returns_first_non_none_and_short_circuits(self) -> None:
        bus = PluginHookBus()
        low_called = False

        def failing(payload: Mapping[str, Any]) -> None:
            raise RuntimeError("ignored")

        def low_priority(payload: Mapping[str, Any]) -> None:
            nonlocal low_called
            low_called = True

        bus.register("work", failing, "plugin-fail", priority=30)
        bus.register("work", lambda payload: None, "plugin-none", priority=20)
        bus.register("work", lambda payload: 0, "plugin-zero", priority=10)
        bus.register("work", low_priority, "plugin-low", priority=0)

        result = bus.emit_first("work", {})

        self.assertEqual(result, 0)
        self.assertIsNotNone(result)
        self.assertFalse(low_called)

    def test_emit_first_does_not_consume_uninvoked_once_handlers(self) -> None:
        bus = PluginHookBus()
        high = bus.register("work", lambda payload: "stop", "plugin-high", priority=10)
        bus.register("work", lambda payload: "later", "plugin-once", once=True)

        self.assertEqual(bus.emit_first("work", {}), "stop")
        self.assertEqual(bus.handler_count("work"), 2)
        self.assertEqual(bus.unregister(high), 1)
        self.assertEqual(bus.emit_first("work", {}), "later")
        self.assertEqual(bus.handler_count("work"), 0)

    def test_emit_first_returns_none_when_no_handler_returns_non_none(self) -> None:
        bus = PluginHookBus()
        once_calls = 0

        def once_none(payload: Mapping[str, Any]) -> None:
            nonlocal once_calls
            once_calls += 1

        bus.register("work", once_none, "plugin-once", priority=10, once=True)
        bus.register(
            "work",
            lambda payload: (_ for _ in ()).throw(ValueError("bad")),
            "plugin-bad",
        )
        bus.register("work", lambda payload: None, "plugin-none", priority=-10)

        self.assertIsNone(bus.emit_first("work", {}))
        self.assertEqual(once_calls, 1)
        self.assertEqual(bus.handler_count("work"), 2)

    def test_list_hooks_and_handler_count_cover_declared_and_active_hooks(self) -> None:
        bus = PluginHookBus()
        bus.declare_hook("before_run", "Before run")
        bus.declare_hook("after_run", "After run")
        bus.register("before_run", lambda payload: None, "plugin-a")
        bus.register("before_run", lambda payload: None, "plugin-b")
        bus.register("custom", lambda payload: None, "plugin-a")

        self.assertEqual(bus.list_hooks(), ["before_run", "after_run", "custom"])
        self.assertEqual(bus.handler_count(), 3)
        self.assertEqual(bus.handler_count("before_run"), 2)
        self.assertEqual(bus.handler_count("after_run"), 0)
        self.assertEqual(bus.handler_count("custom"), 1)
        self.assertEqual(bus.handler_count("unknown"), 0)


if __name__ == "__main__":
    unittest.main()
