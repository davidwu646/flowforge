"""Tests for plugin lifecycle state management and transition history."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from threading import Event, Thread
from typing import Any

from flowforge.plugins import (
    PluginConflictError,
    PluginError,
    PluginHookError,
    PluginLifecycleError,
    PluginLifecycleManager,
    PluginManifest,
    PluginManifestError,
    PluginNotFoundError,
    PluginState,
    PluginTransitionError,
    PluginValidationError,
    VALID_TRANSITIONS,
)


def make_manifest(name: str = "demo-plugin", **overrides: Any) -> PluginManifest:
    values: dict[str, Any] = {
        "name": name,
        "version": "1.0.0",
        "api_version": "1.0",
        "description": "Lifecycle test plugin",
        "author": "FlowForge",
        "entry_point": "demo_plugin:manifest",
        "capabilities": frozenset({"network"}),
        "min_flowforge_version": "0.6.0",
    }
    values.update(overrides)
    return PluginManifest(**values)


class PluginLifecycleStateMachineTests(unittest.TestCase):
    def test_valid_transition_table_covers_every_state(self) -> None:
        expected = {
            PluginState.DISCOVERED: frozenset(
                {PluginState.VALIDATED, PluginState.FAILED}
            ),
            PluginState.VALIDATED: frozenset(
                {PluginState.ENABLED, PluginState.FAILED}
            ),
            PluginState.ENABLED: frozenset(
                {PluginState.DISABLED, PluginState.FAILED}
            ),
            PluginState.DISABLED: frozenset(
                {PluginState.ENABLED, PluginState.FAILED}
            ),
            PluginState.FAILED: frozenset({PluginState.DISCOVERED}),
        }

        self.assertEqual(set(VALID_TRANSITIONS), set(PluginState))
        for state, targets in expected.items():
            with self.subTest(state=state.value):
                self.assertEqual(VALID_TRANSITIONS[state], targets)
        self.assertEqual(PluginState.ENABLED, "enabled")
        with self.assertRaises(TypeError):
            VALID_TRANSITIONS[PluginState.DISCOVERED] = frozenset()

    def test_register_starts_discovered_and_rejects_duplicates(self) -> None:
        manager = PluginLifecycleManager()
        manifest = make_manifest()

        self.assertIs(manager.register(manifest), manifest)
        self.assertEqual(manager.get("demo-plugin"), manifest)
        self.assertEqual(manager.state("demo-plugin"), PluginState.DISCOVERED)
        self.assertEqual(manager.history("demo-plugin"), [])
        self.assertIn("demo-plugin", manager)
        self.assertEqual(len(manager), 1)

        with self.assertRaises(PluginConflictError) as caught:
            manager.register(manifest)
        self.assertEqual(caught.exception.details["name"], "demo-plugin")
        self.assertEqual(len(manager), 1)
        self.assertEqual(manager.state("demo-plugin"), PluginState.DISCOVERED)

    def test_register_rejects_non_manifest_values(self) -> None:
        manager = PluginLifecycleManager()

        with self.assertRaises(PluginManifestError) as caught:
            manager.register({"name": "demo-plugin"})
        self.assertEqual(caught.exception.field, "manifest")
        self.assertEqual(caught.exception.details["value_type"], "dict")
        self.assertEqual(len(manager), 0)

    def test_complete_valid_lifecycle_path(self) -> None:
        manager = PluginLifecycleManager()
        manager.register(make_manifest())

        self.assertEqual(
            manager.validate("demo-plugin"),
            PluginState.VALIDATED,
        )
        self.assertEqual(manager.enable("demo-plugin"), PluginState.ENABLED)
        self.assertEqual(manager.disable("demo-plugin"), PluginState.DISABLED)
        self.assertEqual(manager.enable("demo-plugin"), PluginState.ENABLED)
        self.assertEqual(manager.state("demo-plugin"), PluginState.ENABLED)
        self.assertEqual(
            [
                (event.from_state, event.to_state)
                for event in manager.history("demo-plugin")
            ],
            [
                (PluginState.DISCOVERED, PluginState.VALIDATED),
                (PluginState.VALIDATED, PluginState.ENABLED),
                (PluginState.ENABLED, PluginState.DISABLED),
                (PluginState.DISABLED, PluginState.ENABLED),
            ],
        )

    def test_illegal_transitions_report_current_and_target_states(self) -> None:
        discovered = PluginLifecycleManager()
        discovered.register(make_manifest())
        self._assert_invalid_transition(
            discovered,
            "enable",
            PluginState.DISCOVERED,
            PluginState.ENABLED,
        )
        self.assertEqual(discovered.history("demo-plugin"), [])

        validated = PluginLifecycleManager()
        validated.register(make_manifest())
        validated.validate("demo-plugin")
        self._assert_invalid_transition(
            validated,
            "validate",
            PluginState.VALIDATED,
            PluginState.VALIDATED,
        )
        self._assert_invalid_transition(
            validated,
            "disable",
            PluginState.VALIDATED,
            PluginState.DISABLED,
        )
        self._assert_invalid_transition(
            validated,
            "reset",
            PluginState.VALIDATED,
            PluginState.DISCOVERED,
        )
        self.assertEqual(len(validated.history("demo-plugin")), 1)

        enabled = PluginLifecycleManager()
        enabled.register(make_manifest())
        enabled.validate("demo-plugin")
        enabled.enable("demo-plugin")
        self._assert_invalid_transition(
            enabled,
            "reset",
            PluginState.ENABLED,
            PluginState.DISCOVERED,
        )

        failed = PluginLifecycleManager()
        failed.register(make_manifest())
        failed.mark_failed("demo-plugin", "broken")
        self._assert_invalid_transition(
            failed,
            "mark_failed",
            PluginState.FAILED,
            PluginState.FAILED,
        )

    def _assert_invalid_transition(
        self,
        manager: PluginLifecycleManager,
        operation: str,
        current_state: PluginState,
        target_state: PluginState,
    ) -> None:
        with self.assertRaises(PluginTransitionError) as caught:
            getattr(manager, operation)("demo-plugin")
        error = caught.exception
        self.assertIsInstance(error, PluginLifecycleError)
        self.assertIsInstance(error, PluginError)
        self.assertEqual(error.from_state, current_state)
        self.assertEqual(error.to_state, target_state)
        self.assertEqual(
            error.details["current_state"],
            current_state.value,
        )
        self.assertEqual(error.details["target_state"], target_state.value)
        self.assertIn(current_state.value, str(error))
        self.assertIn(target_state.value, str(error))

    def test_validate_success_records_event_with_injected_clock(self) -> None:
        timestamps = [
            datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
            datetime(2026, 1, 2, 3, 4, 6, tzinfo=timezone.utc),
        ]

        def clock() -> datetime:
            return timestamps.pop(0)

        manager = PluginLifecycleManager(clock=clock)
        manager.register(make_manifest())

        manager.validate("demo-plugin", reason="schema accepted")
        manager.enable("demo-plugin", reason="ready for traffic")

        history = manager.history("demo-plugin")
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0].plugin_name, "demo-plugin")
        self.assertEqual(history[0].plugin, "demo-plugin")
        self.assertEqual(history[0].from_state, PluginState.DISCOVERED)
        self.assertEqual(history[0].to_state, PluginState.VALIDATED)
        self.assertEqual(history[0].reason, "schema accepted")
        self.assertEqual(
            history[0].timestamp,
            datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        )
        self.assertEqual(history[1].from_state, PluginState.VALIDATED)
        self.assertEqual(history[1].to_state, PluginState.ENABLED)
        self.assertEqual(history[1].reason, "ready for traffic")
        self.assertEqual(
            history[1].timestamp,
            datetime(2026, 1, 2, 3, 4, 6, tzinfo=timezone.utc),
        )

    def test_validate_callback_failure_moves_to_failed_and_records_reason(
        self,
    ) -> None:
        def validator(manifest: PluginManifest) -> None:
            raise ValueError(f"bad manifest: {manifest.name}")

        manager = PluginLifecycleManager(validator=validator)
        manager.register(make_manifest())

        with self.assertRaises(PluginValidationError) as caught:
            manager.validate("demo-plugin")

        error = caught.exception
        self.assertIsInstance(error, PluginLifecycleError)
        self.assertEqual(error.reason, "bad manifest: demo-plugin")
        self.assertEqual(error.error_type, "ValueError")
        self.assertIsInstance(error.__cause__, ValueError)
        self.assertEqual(manager.state("demo-plugin"), PluginState.FAILED)
        self.assertEqual(
            manager.failure_reason("demo-plugin"),
            "bad manifest: demo-plugin",
        )
        history = manager.history("demo-plugin")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].from_state, PluginState.DISCOVERED)
        self.assertEqual(history[0].to_state, PluginState.FAILED)
        self.assertEqual(history[0].reason, "bad manifest: demo-plugin")

    def test_validate_callback_returning_false_marks_plugin_failed(self) -> None:
        manager = PluginLifecycleManager(
            validator=lambda manifest: False,
        )
        manager.register(make_manifest())

        with self.assertRaises(PluginValidationError) as caught:
            manager.validate("demo-plugin")

        self.assertEqual(caught.exception.reason, "validator returned False")
        self.assertEqual(manager.state("demo-plugin"), PluginState.FAILED)
        self.assertEqual(
            manager.history("demo-plugin")[-1].reason,
            "validator returned False",
        )

    def test_validate_callback_runs_outside_lock(self) -> None:
        observed_counts: list[int] = []
        manager: PluginLifecycleManager | None = None

        def validator(manifest: PluginManifest) -> None:
            if manager is None:
                raise RuntimeError("manager not initialized")
            summary = manager.status()
            observed_counts.append(summary.counts[PluginState.DISCOVERED])
            history = manager.history(manifest.name)
            if history:
                raise RuntimeError("history should be empty during validation")

        manager = PluginLifecycleManager(validator=validator)
        manager.register(make_manifest())

        self.assertEqual(
            manager.validate("demo-plugin"),
            PluginState.VALIDATED,
        )
        self.assertEqual(observed_counts, [1])

    def test_per_call_validator_overrides_manager_validator(self) -> None:
        def rejecting_validator(manifest: PluginManifest) -> None:
            raise RuntimeError("manager validator should not run")

        manager = PluginLifecycleManager(validator=rejecting_validator)
        manager.register(make_manifest())

        self.assertEqual(
            manager.validate("demo-plugin", lambda manifest: True),
            PluginState.VALIDATED,
        )
        self.assertEqual(manager.history("demo-plugin")[-1].reason, "validation passed")


class PluginLifecycleHookTests(unittest.TestCase):
    def test_enable_hook_success_runs_outside_lock(self) -> None:
        observed_manifests: list[PluginManifest] = []
        observed_states: list[PluginState] = []
        manager: PluginLifecycleManager | None = None

        def on_enable(manifest: PluginManifest) -> None:
            if manager is None:
                raise RuntimeError("manager not initialized")
            observed_manifests.append(manifest)
            manager.status()
            observed_states.append(manager.state(manifest.name))

        manager = PluginLifecycleManager(on_enable=on_enable)
        manifest = make_manifest()
        manager.register(manifest)
        manager.validate("demo-plugin")

        self.assertEqual(manager.enable("demo-plugin"), PluginState.ENABLED)
        self.assertEqual(observed_manifests, [manifest])
        self.assertEqual(observed_states, [PluginState.VALIDATED])
        self.assertEqual(manager.state("demo-plugin"), PluginState.ENABLED)
        self.assertEqual(
            manager.history("demo-plugin")[-1].to_state,
            PluginState.ENABLED,
        )

    def test_disable_hook_success_transitions_enabled_to_disabled(self) -> None:
        observed_manifests: list[PluginManifest] = []

        def on_disable(manifest: PluginManifest) -> None:
            observed_manifests.append(manifest)

        manager = PluginLifecycleManager(on_disable=on_disable)
        manifest = make_manifest()
        manager.register(manifest)
        manager.validate("demo-plugin")
        manager.enable("demo-plugin")

        self.assertEqual(manager.disable("demo-plugin"), PluginState.DISABLED)
        self.assertEqual(observed_manifests, [manifest])
        self.assertEqual(manager.state("demo-plugin"), PluginState.DISABLED)
        last_event = manager.history("demo-plugin")[-1]
        self.assertEqual(last_event.from_state, PluginState.ENABLED)
        self.assertEqual(last_event.to_state, PluginState.DISABLED)

    def test_enable_hook_failure_rolls_back_and_can_be_retried(self) -> None:
        should_fail = True

        def on_enable(manifest: PluginManifest) -> None:
            if should_fail:
                raise RuntimeError("enable hook exploded")

        manager = PluginLifecycleManager(on_enable=on_enable)
        manager.register(make_manifest())
        manager.validate("demo-plugin")

        with self.assertRaises(PluginHookError) as caught:
            manager.enable("demo-plugin")

        error = caught.exception
        self.assertIsInstance(error, PluginLifecycleError)
        self.assertIsInstance(error, PluginError)
        self.assertEqual(error.hook_name, "on_enable")
        self.assertEqual(error.reason, "enable hook exploded")
        self.assertEqual(error.from_state, PluginState.VALIDATED)
        self.assertEqual(error.to_state, PluginState.ENABLED)
        self.assertIsInstance(error.__cause__, RuntimeError)
        self.assertEqual(manager.state("demo-plugin"), PluginState.VALIDATED)

        failed_event = manager.history("demo-plugin")[-1]
        self.assertEqual(failed_event.from_state, PluginState.VALIDATED)
        self.assertEqual(failed_event.to_state, PluginState.ENABLED)
        self.assertIn("on_enable hook failed", failed_event.reason)
        self.assertIn("enable hook exploded", failed_event.reason)
        summary = manager.status()
        self.assertEqual(summary.counts[PluginState.VALIDATED], 1)
        self.assertEqual(summary.counts[PluginState.ENABLED], 0)
        self.assertEqual(summary.counts[PluginState.FAILED], 0)

        should_fail = False
        self.assertEqual(manager.enable("demo-plugin"), PluginState.ENABLED)
        self.assertEqual(manager.state("demo-plugin"), PluginState.ENABLED)
        self.assertEqual(len(manager.history("demo-plugin")), 3)

    def test_disable_hook_failure_rolls_back_to_enabled(self) -> None:
        def on_disable(manifest: PluginManifest) -> None:
            raise OSError("cannot release resources")

        manager = PluginLifecycleManager(on_disable=on_disable)
        manager.register(make_manifest())
        manager.validate("demo-plugin")
        manager.enable("demo-plugin")

        with self.assertRaises(PluginHookError) as caught:
            manager.disable("demo-plugin")

        error = caught.exception
        self.assertEqual(error.hook_name, "on_disable")
        self.assertEqual(error.from_state, PluginState.ENABLED)
        self.assertEqual(error.to_state, PluginState.DISABLED)
        self.assertEqual(manager.state("demo-plugin"), PluginState.ENABLED)
        failed_event = manager.history("demo-plugin")[-1]
        self.assertEqual(failed_event.from_state, PluginState.ENABLED)
        self.assertEqual(failed_event.to_state, PluginState.DISABLED)
        self.assertIn("cannot release resources", failed_event.reason)
        self.assertEqual(
            manager.status().counts[PluginState.ENABLED],
            1,
        )


class PluginLifecycleRetryAndSummaryTests(unittest.TestCase):
    def test_reset_after_validation_failure_allows_retry(self) -> None:
        attempts = 0

        def validator(manifest: PluginManifest) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ValueError("first attempt failed")

        manager = PluginLifecycleManager(validator=validator)
        manager.register(make_manifest())

        with self.assertRaises(PluginValidationError):
            manager.validate("demo-plugin")
        self.assertEqual(manager.state("demo-plugin"), PluginState.FAILED)

        self.assertEqual(
            manager.reset("demo-plugin", "retry validation"),
            PluginState.DISCOVERED,
        )
        self.assertIsNone(manager.failure_reason("demo-plugin"))
        self.assertEqual(
            manager.validate("demo-plugin"),
            PluginState.VALIDATED,
        )
        self.assertEqual(attempts, 2)
        self.assertEqual(
            [
                (event.from_state, event.to_state)
                for event in manager.history("demo-plugin")
            ],
            [
                (PluginState.DISCOVERED, PluginState.FAILED),
                (PluginState.FAILED, PluginState.DISCOVERED),
                (PluginState.DISCOVERED, PluginState.VALIDATED),
            ],
        )

    def test_mark_failed_reset_and_retry_through_enable(self) -> None:
        manager = PluginLifecycleManager()
        manager.register(make_manifest())
        manager.validate("demo-plugin")
        manager.enable("demo-plugin")

        self.assertEqual(
            manager.mark_failed("demo-plugin", "runtime crash"),
            PluginState.FAILED,
        )
        self.assertEqual(
            manager.failure_reason("demo-plugin"),
            "runtime crash",
        )
        failed_event = manager.history("demo-plugin")[-1]
        self.assertEqual(failed_event.from_state, PluginState.ENABLED)
        self.assertEqual(failed_event.to_state, PluginState.FAILED)
        self.assertEqual(failed_event.reason, "runtime crash")

        self.assertEqual(manager.reset("demo-plugin"), PluginState.DISCOVERED)
        self.assertEqual(manager.validate("demo-plugin"), PluginState.VALIDATED)
        self.assertEqual(manager.enable("demo-plugin"), PluginState.ENABLED)
        history = manager.history("demo-plugin")
        self.assertEqual(history[-1].to_state, PluginState.ENABLED)
        self.assertEqual(history[-2].to_state, PluginState.VALIDATED)
        self.assertEqual(history[-3].reason, "reset")

    def test_failed_plugin_requires_reset_before_validation(self) -> None:
        manager = PluginLifecycleManager()
        manager.register(make_manifest())
        manager.mark_failed("demo-plugin", "initial failure")

        with self.assertRaises(PluginTransitionError) as caught:
            manager.validate("demo-plugin")
        self.assertEqual(caught.exception.from_state, PluginState.FAILED)
        self.assertEqual(caught.exception.to_state, PluginState.VALIDATED)
        self.assertEqual(manager.state("demo-plugin"), PluginState.FAILED)

    def test_history_order_and_immutable_event_snapshots(self) -> None:
        timestamps = [
            datetime(2026, 2, 1, 10, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 2, 1, 10, 0, 1, tzinfo=timezone.utc),
            datetime(2026, 2, 1, 10, 0, 2, tzinfo=timezone.utc),
        ]

        def clock() -> datetime:
            return timestamps.pop(0)

        manager = PluginLifecycleManager(clock=clock)
        manager.register(make_manifest())
        manager.validate("demo-plugin")
        manager.enable("demo-plugin")
        manager.disable("demo-plugin")

        history = manager.history("demo-plugin")
        self.assertEqual(
            [event.timestamp for event in history],
            [
                datetime(2026, 2, 1, 10, 0, 0, tzinfo=timezone.utc),
                datetime(2026, 2, 1, 10, 0, 1, tzinfo=timezone.utc),
                datetime(2026, 2, 1, 10, 0, 2, tzinfo=timezone.utc),
            ],
        )
        with self.assertRaises(FrozenInstanceError):
            setattr(history[0], "reason", "mutated")

        history.clear()
        self.assertEqual(len(manager.history("demo-plugin")), 3)

    def test_status_summary_counts_and_groups_sorted_plugins(self) -> None:
        manager = PluginLifecycleManager()
        for name in ("zeta", "alpha", "beta", "gamma"):
            manager.register(make_manifest(name))

        manager.validate("alpha")
        manager.validate("beta")
        manager.enable("beta")
        manager.mark_failed("zeta", "broken")

        summary = manager.status()
        self.assertTrue(summary["counts"]["discovered"] == 1)
        self.assertEqual(summary["counts"]["validated"], 1)
        self.assertEqual(summary["counts"]["enabled"], 1)
        self.assertEqual(summary["counts"]["disabled"], 0)
        self.assertEqual(summary["counts"]["failed"], 1)
        self.assertEqual(summary.counts[PluginState.DISCOVERED], 1)
        self.assertEqual(summary.plugins[PluginState.DISCOVERED], ["gamma"])
        self.assertEqual(summary.plugins["validated"], ["alpha"])
        self.assertEqual(summary["enabled"], ["beta"])
        self.assertEqual(summary.by_state[PluginState.FAILED], ["zeta"])
        self.assertEqual(summary.by_status["disabled"], [])
        self.assertEqual(summary.total, 4)
        self.assertEqual(
            set(summary["plugins"]),
            set(PluginState),
        )

    def test_unknown_plugin_operations_raise_not_found(self) -> None:
        manager = PluginLifecycleManager()
        operations = [
            ("validate", lambda: manager.validate("missing")),
            ("enable", lambda: manager.enable("missing")),
            ("disable", lambda: manager.disable("missing")),
            ("mark_failed", lambda: manager.mark_failed("missing")),
            ("reset", lambda: manager.reset("missing")),
            ("state", lambda: manager.state("missing")),
            ("get", lambda: manager.get("missing")),
            ("manifest", lambda: manager.manifest("missing")),
            ("failure_reason", lambda: manager.failure_reason("missing")),
            ("history", lambda: manager.history("missing")),
        ]

        for label, operation in operations:
            with self.subTest(label=label):
                with self.assertRaises(PluginNotFoundError) as caught:
                    operation()
                self.assertEqual(caught.exception.details["name"], "missing")
                self.assertIn("missing", str(caught.exception))

    def test_pending_transition_rejects_concurrent_operation(self) -> None:
        started = Event()
        release = Event()
        thread_errors: list[BaseException] = []

        def on_enable(manifest: PluginManifest) -> None:
            started.set()
            if not release.wait(timeout=2):
                raise RuntimeError("hook timed out waiting for release")

        manager = PluginLifecycleManager(on_enable=on_enable)
        manager.register(make_manifest())
        manager.validate("demo-plugin")

        def run_enable() -> None:
            try:
                manager.enable("demo-plugin")
            except BaseException as exc:
                thread_errors.append(exc)

        worker = Thread(target=run_enable)
        worker.start()
        try:
            self.assertTrue(started.wait(timeout=1))
            summary = manager.status()
            self.assertEqual(summary.counts[PluginState.VALIDATED], 1)
            with self.assertRaises(PluginTransitionError) as caught:
                manager.enable("demo-plugin")
            self.assertIn("pending transition", str(caught.exception))
        finally:
            release.set()
            worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(thread_errors, [])
        self.assertEqual(manager.state("demo-plugin"), PluginState.ENABLED)
        self.assertEqual(len(manager.history("demo-plugin")), 2)


if __name__ == "__main__":
    unittest.main()
