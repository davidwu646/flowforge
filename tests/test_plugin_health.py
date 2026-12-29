"""Unit tests for synchronous plugin health monitoring and circuit breaking."""

from __future__ import annotations

import threading
import unittest

from flowforge.plugins import (
    CircuitState,
    HealthCheckResult,
    HealthStatus,
    PluginConflictError,
    PluginHealthMonitor,
    PluginNotFoundError,
)


class FakeClock:
    """Deterministic callable clock for health monitor tests."""

    def __init__(self, initial: float = 0.0) -> None:
        self.current = initial

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


class PluginHealthMonitorTest(unittest.TestCase):
    """Behavioral tests for ``PluginHealthMonitor``."""

    def test_initial_status_is_healthy_with_closed_circuit(self) -> None:
        monitor = PluginHealthMonitor(failure_threshold=2, clock=FakeClock())
        monitor.register("alpha", lambda: "healthy")

        status = monitor.status("alpha")

        self.assertEqual(status["plugin"], "alpha")
        self.assertEqual(status["status"], HealthStatus.HEALTHY)
        self.assertEqual(status["circuit_state"], CircuitState.CLOSED)
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertEqual(status["remaining_cooldown"], 0.0)
        self.assertIsNone(status["last_result"])

    def test_run_checks_records_latency_and_timestamp_from_clock(self) -> None:
        clock = FakeClock(100.0)
        monitor = PluginHealthMonitor(clock=clock)

        def check() -> str:
            clock.advance(0.025)
            return "healthy"

        monitor.register("alpha", check)
        results = monitor.run_checks()

        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertIsInstance(result, HealthCheckResult)
        self.assertEqual(result.plugin, "alpha")
        self.assertIs(result.status, HealthStatus.HEALTHY)
        self.assertAlmostEqual(result.latency_ms, 25.0)
        self.assertEqual(result.checked_at, 100.025)
        self.assertIs(result.circuit_state, CircuitState.CLOSED)
        self.assertFalse(result.skipped)
        self.assertIs(results["alpha"], result)

    def test_run_checks_supports_all_three_health_states(self) -> None:
        monitor = PluginHealthMonitor()
        monitor.register("healthy", lambda: "healthy")
        monitor.register("degraded", lambda: ("degraded", "slow backend"))
        monitor.register("unhealthy", lambda: HealthStatus.UNHEALTHY)

        results = monitor.run_checks()
        by_name = results.by_plugin()

        self.assertIs(by_name["healthy"].status, HealthStatus.HEALTHY)
        self.assertIs(by_name["degraded"].status, HealthStatus.DEGRADED)
        self.assertEqual(by_name["degraded"].message, "slow backend")
        self.assertIs(by_name["unhealthy"].status, HealthStatus.UNHEALTHY)

    def test_callback_exception_is_isolated_and_preserves_error_details(self) -> None:
        monitor = PluginHealthMonitor(clock=FakeClock())
        calls: list[str] = []

        def broken() -> None:
            calls.append("broken")
            raise ValueError("database unavailable")

        def working() -> str:
            calls.append("working")
            return "healthy"

        monitor.register("broken", broken)
        monitor.register("working", working)

        results = monitor.run_checks()

        self.assertEqual(calls, ["broken", "working"])
        broken_result = results["broken"]
        self.assertIs(broken_result.status, HealthStatus.UNHEALTHY)
        self.assertEqual(broken_result.error_type, "ValueError")
        self.assertEqual(broken_result.error_message, "database unavailable")
        self.assertIn("ValueError", broken_result.message)
        self.assertIn("database unavailable", broken_result.message)
        self.assertIs(results["working"].status, HealthStatus.HEALTHY)

    def test_invalid_check_return_value_is_isolated_as_unhealthy(self) -> None:
        monitor = PluginHealthMonitor(clock=FakeClock())
        monitor.register("invalid", lambda: object())
        monitor.register("healthy", lambda: None)

        results = monitor.run_checks()

        self.assertIs(results["invalid"].status, HealthStatus.UNHEALTHY)
        self.assertEqual(results["invalid"].error_type, "InvalidHealthCheckResult")
        self.assertIs(results["healthy"].status, HealthStatus.HEALTHY)

    def test_circuit_opens_after_configured_consecutive_failures(self) -> None:
        clock = FakeClock()
        monitor = PluginHealthMonitor(
            failure_threshold=2, cooldown_seconds=30.0, clock=clock
        )
        monitor.register(
            "alpha", lambda: (_ for _ in ()).throw(RuntimeError("still down"))
        )

        first = monitor.run_checks()["alpha"]
        second = monitor.run_checks()["alpha"]

        self.assertIs(first.circuit_state, CircuitState.CLOSED)
        self.assertIs(second.circuit_state, CircuitState.OPEN)
        self.assertEqual(second.circuit_state, CircuitState.OPEN)
        status = monitor.status("alpha")
        self.assertEqual(status["consecutive_failures"], 2)
        self.assertEqual(status["remaining_cooldown"], 30.0)
        self.assertIn("alpha", monitor.summary()["open_plugins"])

    def test_open_circuit_skips_checks_and_reports_remaining_cooldown(self) -> None:
        clock = FakeClock()
        calls = 0

        def fail() -> str:
            nonlocal calls
            calls += 1
            return "unhealthy"

        monitor = PluginHealthMonitor(
            failure_threshold=1, cooldown_seconds=60.0, clock=clock
        )
        monitor.register("alpha", fail)
        monitor.run_checks()
        clock.advance(15.0)

        result = monitor.run_checks()["alpha"]

        self.assertEqual(calls, 1)
        self.assertTrue(result.skipped)
        self.assertIs(result.status, HealthStatus.UNHEALTHY)
        self.assertIs(result.circuit_state, CircuitState.OPEN)
        self.assertEqual(result.remaining_cooldown, 45.0)
        self.assertEqual(result.checked_at, 15.0)
        self.assertIn("cooldown", result.message)

    def test_half_open_probe_success_closes_circuit_and_resets_failures(self) -> None:
        clock = FakeClock()
        outcomes = iter(["unhealthy", "healthy"])
        calls = 0

        def check() -> str:
            nonlocal calls
            calls += 1
            return next(outcomes)

        monitor = PluginHealthMonitor(
            failure_threshold=1, cooldown_seconds=10.0, clock=clock
        )
        monitor.register("alpha", check)
        monitor.run_checks()
        clock.advance(10.0)

        result = monitor.run_checks()["alpha"]
        status = monitor.status("alpha")

        self.assertEqual(calls, 2)
        self.assertFalse(result.skipped)
        self.assertIs(result.status, HealthStatus.HEALTHY)
        self.assertIs(result.circuit_state, CircuitState.CLOSED)
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertEqual(status["remaining_cooldown"], 0.0)

    def test_half_open_probe_failure_reopens_and_resets_cooldown(self) -> None:
        clock = FakeClock()
        calls = 0

        def always_fail() -> str:
            nonlocal calls
            calls += 1
            return "unhealthy"

        monitor = PluginHealthMonitor(
            failure_threshold=1, cooldown_seconds=20.0, clock=clock
        )
        monitor.register("alpha", always_fail)
        monitor.run_checks()
        clock.advance(20.0)
        reopened = monitor.run_checks()["alpha"]
        reopened_at = clock.current

        self.assertEqual(calls, 2)
        self.assertIs(reopened.circuit_state, CircuitState.OPEN)
        self.assertEqual(reopened.remaining_cooldown, 20.0)
        self.assertEqual(monitor.status("alpha")["consecutive_failures"], 2)

        clock.advance(5.0)
        skipped = monitor.run_checks()["alpha"]
        self.assertEqual(calls, 2)
        self.assertTrue(skipped.skipped)
        self.assertEqual(skipped.remaining_cooldown, 15.0)
        self.assertEqual(clock.current, reopened_at + 5.0)

    def test_half_open_allows_only_one_probe_at_a_time(self) -> None:
        clock = FakeClock()
        monitor = PluginHealthMonitor(
            failure_threshold=1, cooldown_seconds=5.0, clock=clock
        )
        monitor.register("alpha", lambda: "unhealthy")
        monitor.run_checks()
        clock.advance(10.0)

        results = monitor.run_checks()

        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].skipped)
        self.assertIs(results[0].circuit_state, CircuitState.OPEN)

    def test_degraded_results_reset_consecutive_failures_while_closed(self) -> None:
        clock = FakeClock()
        outcomes = iter(["unhealthy", "degraded", "unhealthy"])
        monitor = PluginHealthMonitor(
            failure_threshold=2, cooldown_seconds=30.0, clock=clock
        )
        monitor.register("alpha", lambda: next(outcomes))

        first = monitor.run_checks()["alpha"]
        second = monitor.run_checks()["alpha"]
        self.assertIs(first.circuit_state, CircuitState.CLOSED)
        self.assertIs(second.status, HealthStatus.DEGRADED)
        self.assertEqual(monitor.status("alpha")["consecutive_failures"], 0)

        third = monitor.run_checks()["alpha"]
        self.assertIs(third.circuit_state, CircuitState.CLOSED)
        self.assertEqual(monitor.status("alpha")["consecutive_failures"], 1)

    def test_summary_counts_and_overall_health_semantics(self) -> None:
        monitor = PluginHealthMonitor(failure_threshold=3, clock=FakeClock())
        monitor.register("healthy", lambda: "healthy")
        monitor.register("degraded", lambda: "degraded")

        monitor.run_checks()
        summary = monitor.summary()

        self.assertTrue(summary["healthy"])
        self.assertEqual(summary["total"], 2)
        self.assertEqual(
            summary["counts"], {"healthy": 1, "degraded": 1, "unhealthy": 0}
        )
        self.assertEqual(summary["open_plugins"], [])
        self.assertEqual(summary["degraded_plugins"], ["degraded"])

    def test_unhealthy_plugin_makes_overall_summary_unhealthy(self) -> None:
        monitor = PluginHealthMonitor(failure_threshold=3, clock=FakeClock())
        monitor.register("healthy", lambda: "healthy")
        monitor.register("unhealthy", lambda: "unhealthy")

        monitor.run_checks()
        summary = monitor.summary()

        self.assertFalse(summary.healthy)
        self.assertEqual(summary.counts["unhealthy"], 1)
        self.assertEqual(summary.unhealthy_plugins, ["unhealthy"])
        self.assertEqual(summary.open_plugins, [])

    def test_open_circuit_makes_overall_summary_unhealthy(self) -> None:
        monitor = PluginHealthMonitor(failure_threshold=1, clock=FakeClock())
        monitor.register("alpha", lambda: "unhealthy")
        monitor.register("beta", lambda: "healthy")

        monitor.run_checks()
        summary = monitor.summary()

        self.assertFalse(summary["healthy"])
        self.assertEqual(summary["open_plugins"], ["alpha"])
        self.assertEqual(summary["counts"]["healthy"], 1)
        self.assertEqual(summary["counts"]["unhealthy"], 1)

    def test_empty_monitor_summary_is_healthy(self) -> None:
        summary = PluginHealthMonitor().summary()

        self.assertTrue(summary["healthy"])
        self.assertEqual(summary["total"], 0)
        self.assertEqual(
            summary["counts"], {"healthy": 0, "degraded": 0, "unhealthy": 0}
        )

    def test_record_success_closes_open_circuit_and_clears_failures(self) -> None:
        clock = FakeClock()
        monitor = PluginHealthMonitor(
            failure_threshold=1, cooldown_seconds=30.0, clock=clock
        )
        monitor.register("alpha", lambda: "unhealthy")
        monitor.run_checks()

        result = monitor.record_success("alpha", latency_ms=4.5, message="recovered")

        self.assertIs(result.status, HealthStatus.HEALTHY)
        self.assertIs(result.circuit_state, CircuitState.CLOSED)
        self.assertEqual(clock.current, 0.0)
        status = monitor.status("alpha")
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertIs(status["circuit_state"], CircuitState.CLOSED)
        self.assertEqual(status["last_result"].message, "recovered")

    def test_record_failure_opens_circuit_and_reopens_half_open(self) -> None:
        clock = FakeClock()
        monitor = PluginHealthMonitor(
            failure_threshold=1, cooldown_seconds=10.0, clock=clock
        )
        monitor.register("alpha", lambda: "healthy")

        first = monitor.record_failure("alpha", RuntimeError("boom"))
        self.assertIs(first.circuit_state, CircuitState.OPEN)
        self.assertEqual(first.error_type, "RuntimeError")
        self.assertEqual(first.error_message, "boom")

        clock.advance(10.0)
        monitor.run_checks()
        self.assertIs(monitor.status("alpha")["circuit_state"], CircuitState.CLOSED)

        clock.advance(1.0)
        reopened = monitor.record_failure("alpha", error_message="external failure")
        self.assertIs(reopened.circuit_state, CircuitState.OPEN)
        self.assertEqual(reopened.remaining_cooldown, 10.0)

    def test_duplicate_registration_raises_conflict_error(self) -> None:
        monitor = PluginHealthMonitor()
        monitor.register("alpha", lambda: "healthy")

        with self.assertRaises(PluginConflictError) as context:
            monitor.register("alpha", lambda: "healthy")

        self.assertEqual(context.exception.name, "alpha")
        self.assertIn("alpha", str(context.exception))

    def test_unregister_removes_plugin_and_rejects_unknown_plugin(self) -> None:
        monitor = PluginHealthMonitor()
        monitor.register("alpha", lambda: "healthy")
        monitor.register("beta", lambda: "healthy")

        monitor.unregister("alpha")
        self.assertEqual(monitor.plugins, ("beta",))
        self.assertEqual(monitor.run_checks().keys(), ["beta"])

        with self.assertRaises(PluginNotFoundError) as context:
            monitor.unregister("alpha")
        self.assertEqual(context.exception.name, "alpha")

    def test_unknown_plugin_operations_raise_not_found(self) -> None:
        monitor = PluginHealthMonitor()

        with self.assertRaises(PluginNotFoundError):
            monitor.status("missing")
        with self.assertRaises(PluginNotFoundError):
            monitor.record_success("missing")
        with self.assertRaises(PluginNotFoundError):
            monitor.record_failure("missing")

    def test_invalid_registration_and_configuration_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            PluginHealthMonitor(failure_threshold=0)
        with self.assertRaises(ValueError):
            PluginHealthMonitor(cooldown_seconds=-1.0)
        with self.assertRaises(TypeError):
            PluginHealthMonitor(clock=object())  # type: ignore[arg-type]

        monitor = PluginHealthMonitor()
        with self.assertRaises(ValueError):
            monitor.register("", lambda: "healthy")
        with self.assertRaises(TypeError):
            monitor.register("alpha", None)  # type: ignore[arg-type]

    def test_status_reflects_elapsed_cooldown_without_running_checks(self) -> None:
        clock = FakeClock(10.0)
        monitor = PluginHealthMonitor(
            failure_threshold=1, cooldown_seconds=40.0, clock=clock
        )
        monitor.register("alpha", lambda: "unhealthy")
        monitor.run_checks()
        clock.advance(12.5)

        status = monitor.status("alpha")

        self.assertEqual(status["circuit_state"], CircuitState.OPEN)
        self.assertEqual(status["remaining_cooldown"], 27.5)
        self.assertEqual(status["last_checked_at"], 10.0)

    def test_run_checks_is_thread_safe(self) -> None:
        monitor = PluginHealthMonitor(clock=FakeClock())
        calls = 0
        calls_lock = threading.Lock()

        def check() -> str:
            nonlocal calls
            with calls_lock:
                calls += 1
            return "healthy"

        monitor.register("alpha", check)
        errors: list[BaseException] = []

        def run() -> None:
            try:
                for _ in range(50):
                    results = monitor.run_checks()
                    if results["alpha"].status is not HealthStatus.HEALTHY:
                        raise AssertionError("unexpected unhealthy result")
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(calls, 200)


if __name__ == "__main__":
    unittest.main()
