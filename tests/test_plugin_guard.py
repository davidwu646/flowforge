"""Tests for the plugin invocation guard."""

from __future__ import annotations

import inspect
import sys
import time
import unittest
from pathlib import Path
from typing import Any

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from flowforge.plugins.guard import (
    GuardDecision,
    GuardPolicy,
    InvocationResult,
    PluginGuardError,
    PluginInvocationGuard,
)


class FakeClock:
    """Deterministic clock returning predefined readings."""

    def __init__(self, *readings: float) -> None:
        self._readings = iter(readings)
        self.calls = 0

    def __call__(self) -> float:
        self.calls += 1
        try:
            return next(self._readings)
        except StopIteration as exc:
            raise AssertionError("fake clock exhausted") from exc


class GuardPolicyTests(unittest.TestCase):
    def test_default_policy_values(self) -> None:
        policy = GuardPolicy()

        self.assertEqual(policy.max_input_bytes, 1_000_000)
        self.assertEqual(policy.timeout_seconds, 30.0)
        self.assertIsNone(policy.allowed_permissions)
        self.assertTrue(policy.require_enabled)

    def test_custom_policy_values(self) -> None:
        permissions = frozenset({"read", "execute"})
        policy = GuardPolicy(
            max_input_bytes=12,
            timeout_seconds=1.5,
            allowed_permissions=permissions,
            require_enabled=False,
        )

        self.assertEqual(policy.max_input_bytes, 12)
        self.assertEqual(policy.timeout_seconds, 1.5)
        self.assertEqual(policy.allowed_permissions, permissions)
        self.assertFalse(policy.require_enabled)

    def test_negative_max_input_bytes_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            GuardPolicy(max_input_bytes=-1)

    def test_zero_max_input_bytes_is_allowed(self) -> None:
        policy = GuardPolicy(max_input_bytes=0)

        self.assertEqual(policy.max_input_bytes, 0)

    def test_negative_timeout_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            GuardPolicy(timeout_seconds=-0.001)

    def test_zero_timeout_is_allowed(self) -> None:
        policy = GuardPolicy(timeout_seconds=0.0)

        self.assertEqual(policy.timeout_seconds, 0.0)

    def test_guard_uses_default_policy(self) -> None:
        guard = PluginInvocationGuard()

        self.assertEqual(guard.policy, GuardPolicy())

    def test_guard_default_clock_is_monotonic(self) -> None:
        guard = PluginInvocationGuard()

        self.assertIs(guard.clock, time.monotonic)

    def test_guard_accepts_custom_policy_and_clock(self) -> None:
        policy = GuardPolicy(max_input_bytes=5)
        clock = FakeClock(1.0)
        guard = PluginInvocationGuard(policy=policy, clock=clock)

        self.assertIs(guard.policy, policy)
        self.assertIs(guard.clock, clock)


class PluginInvocationGuardCheckTests(unittest.TestCase):
    def _guard(self, **policy_kwargs: Any) -> PluginInvocationGuard:
        return PluginInvocationGuard(GuardPolicy(**policy_kwargs))

    def test_check_allows_safe_invocation(self) -> None:
        guard = self._guard()

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload=None,
        )

        self.assertEqual(decision, GuardDecision(allowed=True, reasons=()))

    def test_check_returns_guard_decision_instance(self) -> None:
        guard = self._guard()

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload=None,
        )

        self.assertIsInstance(decision, GuardDecision)
        self.assertIsInstance(decision.reasons, tuple)

    def test_check_blocks_disabled_plugin_by_default(self) -> None:
        guard = self._guard()

        decision = guard.check(
            enabled=False,
            permissions=(),
            healthy=True,
            payload=None,
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(len(decision.reasons), 1)
        self.assertIn("disabled", decision.reasons[0].lower())

    def test_check_allows_disabled_plugin_when_not_required(self) -> None:
        guard = self._guard(require_enabled=False)

        decision = guard.check(
            enabled=False,
            permissions=(),
            healthy=True,
            payload=None,
        )

        self.assertTrue(decision.allowed)
        self.assertEqual(decision.reasons, ())

    def test_check_blocks_unhealthy_plugin(self) -> None:
        guard = self._guard()

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=False,
            payload=None,
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(len(decision.reasons), 1)
        self.assertIn("unhealthy", decision.reasons[0].lower())

    def test_check_allows_permissions_subset_of_allowlist(self) -> None:
        guard = self._guard(
            allowed_permissions=frozenset({"read", "write", "execute"})
        )

        decision = guard.check(
            enabled=True,
            permissions=("read", "write"),
            healthy=True,
            payload=None,
        )

        self.assertTrue(decision.allowed)

    def test_check_allows_any_permissions_when_allowlist_is_none(self) -> None:
        guard = self._guard(allowed_permissions=None)

        decision = guard.check(
            enabled=True,
            permissions=("admin", "delete"),
            healthy=True,
            payload=None,
        )

        self.assertTrue(decision.allowed)

    def test_check_blocks_permission_outside_allowlist(self) -> None:
        guard = self._guard(allowed_permissions=frozenset({"read"}))

        decision = guard.check(
            enabled=True,
            permissions=("read", "write"),
            healthy=True,
            payload=None,
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(len(decision.reasons), 1)
        self.assertIn("permission", decision.reasons[0].lower())
        self.assertIn("write", decision.reasons[0])

    def test_check_reports_multiple_disallowed_permissions(self) -> None:
        guard = self._guard(allowed_permissions=frozenset({"read"}))

        decision = guard.check(
            enabled=True,
            permissions={"write", "delete"},
            healthy=True,
            payload=None,
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(len(decision.reasons), 1)
        self.assertIn("delete, write", decision.reasons[0])

    def test_check_empty_allowlist_allows_empty_permissions(self) -> None:
        guard = self._guard(allowed_permissions=frozenset())

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload=None,
        )

        self.assertTrue(decision.allowed)

    def test_check_empty_allowlist_blocks_nonempty_permissions(self) -> None:
        guard = self._guard(allowed_permissions=frozenset())

        decision = guard.check(
            enabled=True,
            permissions=("read",),
            healthy=True,
            payload=None,
        )

        self.assertFalse(decision.allowed)
        self.assertIn("read", decision.reasons[0])

    def test_check_accepts_permissions_generator(self) -> None:
        guard = self._guard(allowed_permissions=frozenset({"read"}))
        permissions = (name for name in ("read", "write"))

        decision = guard.check(
            enabled=True,
            permissions=permissions,
            healthy=True,
            payload=None,
        )

        self.assertFalse(decision.allowed)
        self.assertIn("write", decision.reasons[0])

    def test_check_allows_none_payload(self) -> None:
        guard = self._guard(max_input_bytes=0)

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload=None,
        )

        self.assertTrue(decision.allowed)

    def test_check_allows_bytes_payload_at_limit(self) -> None:
        guard = self._guard(max_input_bytes=4)

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload=b"abcd",
        )

        self.assertTrue(decision.allowed)

    def test_check_allows_bytes_payload_below_limit(self) -> None:
        guard = self._guard(max_input_bytes=4)

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload=b"abc",
        )

        self.assertTrue(decision.allowed)

    def test_check_blocks_bytes_payload_over_limit(self) -> None:
        guard = self._guard(max_input_bytes=4)

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload=b"abcde",
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(len(decision.reasons), 1)
        self.assertIn("payload", decision.reasons[0].lower())
        self.assertIn("5", decision.reasons[0])

    def test_check_allows_empty_bytes_payload_with_zero_limit(self) -> None:
        guard = self._guard(max_input_bytes=0)

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload=b"",
        )

        self.assertTrue(decision.allowed)

    def test_check_blocks_nonempty_bytes_payload_with_zero_limit(self) -> None:
        guard = self._guard(max_input_bytes=0)

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload=b"x",
        )

        self.assertFalse(decision.allowed)

    def test_check_counts_str_payload_as_utf8_bytes(self) -> None:
        guard = self._guard(max_input_bytes=3)

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload="éé",
        )

        self.assertFalse(decision.allowed)
        self.assertIn("4 bytes", decision.reasons[0])

    def test_check_allows_str_payload_at_utf8_byte_limit(self) -> None:
        guard = self._guard(max_input_bytes=4)

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload="éé",
        )

        self.assertTrue(decision.allowed)

    def test_check_counts_emoji_as_four_utf8_bytes(self) -> None:
        guard = self._guard(max_input_bytes=3)

        decision = guard.check(
            enabled=True,
            permissions=(),
            healthy=True,
            payload="😀",
        )

        self.assertFalse(decision.allowed)
        self.assertIn("4 bytes", decision.reasons[0])

    def test_check_collects_all_failure_reasons_without_short_circuit(self) -> None:
        guard = self._guard(
            max_input_bytes=4,
            allowed_permissions=frozenset({"read"}),
            require_enabled=True,
        )

        decision = guard.check(
            enabled=False,
            permissions=("write",),
            healthy=False,
            payload="ééé",
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(len(decision.reasons), 4)
        self.assertIn("disabled", decision.reasons[0].lower())
        self.assertIn("permission", decision.reasons[1].lower())
        self.assertIn("unhealthy", decision.reasons[2].lower())
        self.assertIn("payload", decision.reasons[3].lower())

    def test_check_skips_disabled_reason_when_not_required(self) -> None:
        guard = self._guard(
            max_input_bytes=1,
            allowed_permissions=frozenset({"read"}),
            require_enabled=False,
        )

        decision = guard.check(
            enabled=False,
            permissions=("write",),
            healthy=False,
            payload=b"xx",
        )

        self.assertFalse(decision.allowed)
        self.assertEqual(len(decision.reasons), 3)
        self.assertFalse(any("disabled" in reason for reason in decision.reasons))

    def test_check_has_keyword_only_parameters(self) -> None:
        signature = inspect.signature(PluginInvocationGuard.check)
        for name in ("enabled", "permissions", "healthy", "payload"):
            self.assertIs(
                signature.parameters[name].kind,
                inspect.Parameter.KEYWORD_ONLY,
            )


class PluginInvocationGuardInvokeTests(unittest.TestCase):
    def _guard(
        self,
        clock: FakeClock,
        **policy_kwargs: Any,
    ) -> PluginInvocationGuard:
        return PluginInvocationGuard(GuardPolicy(**policy_kwargs), clock=clock)

    def test_invoke_returns_invocation_result(self) -> None:
        clock = FakeClock(10.0, 10.25)
        guard = self._guard(clock)

        result = guard.invoke(lambda: "ok")

        self.assertIsInstance(result, InvocationResult)
        self.assertEqual(result.value, "ok")
        self.assertAlmostEqual(result.duration_seconds, 0.25)
        self.assertEqual(result.decision, GuardDecision(True, ()))

    def test_invoke_passes_positional_and_keyword_arguments(self) -> None:
        def combine(first: int, second: int, *, third: int, fourth: int) -> tuple[int, ...]:
            return first, second, third, fourth

        clock = FakeClock(0.0, 0.1)
        guard = self._guard(clock)

        result = guard.invoke(
            combine,
            1,
            2,
            third=3,
            fourth=4,
        )

        self.assertEqual(result.value, (1, 2, 3, 4))

    def test_invoke_uses_clock_to_measure_duration(self) -> None:
        clock = FakeClock(100.0, 102.5)
        guard = self._guard(clock, timeout_seconds=3.0)

        result = guard.invoke(lambda: None)

        self.assertEqual(clock.calls, 2)
        self.assertAlmostEqual(result.duration_seconds, 2.5)

    def test_invoke_raises_guard_error_when_check_fails(self) -> None:
        clock = FakeClock()
        guard = self._guard(clock)

        with self.assertRaises(PluginGuardError) as context:
            guard.invoke(lambda: "ok", enabled=False)

        self.assertTrue(
            any("disabled" in reason for reason in context.exception.reasons)
        )

    def test_invoke_check_failure_does_not_call_function(self) -> None:
        called: list[bool] = []
        clock = FakeClock()
        guard = self._guard(clock)

        with self.assertRaises(PluginGuardError):
            guard.invoke(lambda: called.append(True), healthy=False)

        self.assertEqual(called, [])

    def test_invoke_check_failure_does_not_read_clock(self) -> None:
        clock = FakeClock()
        guard = self._guard(clock, max_input_bytes=3)

        with self.assertRaises(PluginGuardError):
            guard.invoke(lambda: "ok", payload=b"too large", enabled=True)

        self.assertEqual(clock.calls, 0)

    def test_invoke_blocks_unhealthy_plugin(self) -> None:
        clock = FakeClock()
        guard = self._guard(clock)

        with self.assertRaises(PluginGuardError) as context:
            guard.invoke(lambda: "ok", healthy=False)

        self.assertTrue(
            any("unhealthy" in reason for reason in context.exception.reasons)
        )

    def test_invoke_blocks_disallowed_permission(self) -> None:
        clock = FakeClock()
        guard = self._guard(
            clock,
            allowed_permissions=frozenset({"read"}),
        )

        with self.assertRaises(PluginGuardError) as context:
            guard.invoke(lambda: "ok", permissions=("write",))

        self.assertTrue(
            any("write" in reason for reason in context.exception.reasons)
        )

    def test_invoke_blocks_oversized_payload(self) -> None:
        called: list[bool] = []
        clock = FakeClock()
        guard = self._guard(clock, max_input_bytes=3)

        with self.assertRaises(PluginGuardError) as context:
            guard.invoke(lambda: called.append(True), payload="😀")

        self.assertEqual(called, [])
        self.assertTrue(
            any("payload" in reason for reason in context.exception.reasons)
        )

    def test_invoke_propagates_function_exception_unchanged(self) -> None:
        sentinel = RuntimeError("boom")
        clock = FakeClock(0.0, 0.0)
        guard = self._guard(clock)

        def failing() -> None:
            raise sentinel

        with self.assertRaises(RuntimeError) as context:
            guard.invoke(failing)

        self.assertIs(context.exception, sentinel)

    def test_invoke_propagates_plugin_guard_error_from_function(self) -> None:
        clock = FakeClock(0.0, 0.0)
        guard = self._guard(clock)
        sentinel = PluginGuardError(("inner failure",))

        def failing() -> None:
            raise sentinel

        with self.assertRaises(PluginGuardError) as context:
            guard.invoke(failing)

        self.assertIs(context.exception, sentinel)
        self.assertEqual(context.exception.reasons, ("inner failure",))

    def test_invoke_raises_timeout_error_when_elapsed_exceeds_timeout(self) -> None:
        clock = FakeClock(0.0, 1.5)
        guard = self._guard(clock, timeout_seconds=1.0)

        with self.assertRaises(PluginGuardError) as context:
            guard.invoke(lambda: "late")

        reason = context.exception.reasons[0].lower()
        self.assertIn("timeout", reason)
        self.assertIn("1.5", reason)

    def test_invoke_timeout_only_contains_timeout_reason(self) -> None:
        clock = FakeClock(5.0, 7.0)
        guard = self._guard(clock, timeout_seconds=1.0)

        with self.assertRaises(PluginGuardError) as context:
            guard.invoke(lambda: None)

        self.assertEqual(len(context.exception.reasons), 1)

    def test_invoke_allows_elapsed_equal_to_timeout(self) -> None:
        clock = FakeClock(5.0, 6.0)
        guard = self._guard(clock, timeout_seconds=1.0)

        result = guard.invoke(lambda: "on time")

        self.assertEqual(result.value, "on time")
        self.assertAlmostEqual(result.duration_seconds, 1.0)

    def test_invoke_allows_elapsed_below_timeout(self) -> None:
        clock = FakeClock(5.0, 5.5)
        guard = self._guard(clock, timeout_seconds=1.0)

        result = guard.invoke(lambda: "fast")

        self.assertEqual(result.value, "fast")
        self.assertAlmostEqual(result.duration_seconds, 0.5)

    def test_invoke_zero_timeout_allows_zero_duration(self) -> None:
        clock = FakeClock(1.0, 1.0)
        guard = self._guard(clock, timeout_seconds=0.0)

        result = guard.invoke(lambda: "instant")

        self.assertEqual(result.value, "instant")
        self.assertEqual(result.duration_seconds, 0.0)

    def test_invoke_zero_timeout_blocks_positive_duration(self) -> None:
        clock = FakeClock(1.0, 1.1)
        guard = self._guard(clock, timeout_seconds=0.0)

        with self.assertRaises(PluginGuardError) as context:
            guard.invoke(lambda: "slow")

        self.assertIn("timeout", context.exception.reasons[0].lower())

    def test_invoke_allows_disabled_when_policy_does_not_require_enabled(self) -> None:
        clock = FakeClock(0.0, 0.0)
        guard = self._guard(clock, require_enabled=False)

        result = guard.invoke(lambda: "ok", enabled=False)

        self.assertEqual(result.value, "ok")

    def test_invoke_fn_is_positional_only(self) -> None:
        signature = inspect.signature(PluginInvocationGuard.invoke)

        self.assertIs(
            signature.parameters["fn"].kind,
            inspect.Parameter.POSITIONAL_ONLY,
        )

    def test_invoke_options_are_keyword_only(self) -> None:
        signature = inspect.signature(PluginInvocationGuard.invoke)

        for name in ("enabled", "permissions", "healthy", "payload"):
            self.assertIs(
                signature.parameters[name].kind,
                inspect.Parameter.KEYWORD_ONLY,
            )


class PluginGuardErrorTests(unittest.TestCase):
    def test_plugin_guard_error_is_value_error(self) -> None:
        error = PluginGuardError(("blocked",))

        self.assertIsInstance(error, ValueError)

    def test_plugin_guard_error_preserves_reasons(self) -> None:
        error = PluginGuardError(("first", "second"))

        self.assertEqual(error.reasons, ("first", "second"))
        self.assertIn("first", str(error))
        self.assertIn("second", str(error))


if __name__ == "__main__":
    unittest.main()
