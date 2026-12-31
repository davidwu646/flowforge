import math
import unittest

from flowforge.metrics.errors import (
    DuplicateHealthCheckError,
    HealthValidationError,
)
from flowforge.metrics.health import HealthRegistry


class _Clock:
    def __init__(self, value=0.0):
        self.value = float(value)

    def __call__(self):
        return self.value


class HealthRegistryTests(unittest.TestCase):
    def test_empty_registry_is_up(self):
        report = HealthRegistry(clock=_Clock(10)).check_all()
        self.assertEqual(report["status"], "up")
        self.assertEqual(report["checks"], {})
        self.assertEqual(report["summary"], {"total": 0, "up": 0, "degraded": 0, "down": 0})

    def test_register_and_check_up(self):
        registry = HealthRegistry()
        registry.register("database", lambda: True)
        report = registry.check_all()
        self.assertEqual(report["status"], "up")
        self.assertEqual(report["checks"]["database"]["status"], "up")
        self.assertEqual(report["checks"]["database"]["kind"], "readiness")

    def test_check_down(self):
        registry = HealthRegistry()
        registry.register("database", lambda: False)
        self.assertEqual(registry.check_all()["status"], "down")

    def test_aggregate_degraded(self):
        registry = HealthRegistry()
        registry.register("a", lambda: True)
        registry.register("b", lambda: {"status": "degraded"})
        report = registry.check_all()
        self.assertEqual(report["status"], "degraded")
        self.assertEqual(report["summary"], {"total": 2, "up": 1, "degraded": 1, "down": 0})

    def test_aggregate_down_takes_precedence(self):
        registry = HealthRegistry()
        registry.register("a", lambda: {"status": "degraded"})
        registry.register("b", lambda: False)
        self.assertEqual(registry.check_all()["status"], "down")

    def test_exception_becomes_down(self):
        def broken():
            raise RuntimeError("boom")

        registry = HealthRegistry()
        registry.register("broken", broken)
        result = registry.check_all()["checks"]["broken"]
        self.assertEqual(result["status"], "down")
        self.assertIn("RuntimeError: boom", result["message"])
        self.assertEqual(result["details"], {"error_type": "RuntimeError"})

    def test_mapping_status_alias_ok(self):
        registry = HealthRegistry()
        registry.register("a", lambda: {"status": "ok"})
        self.assertEqual(registry.check_all()["checks"]["a"]["status"], "up")

    def test_mapping_status_degraded(self):
        registry = HealthRegistry()
        registry.register("a", lambda: {"status": "degraded"})
        self.assertEqual(registry.check_all()["checks"]["a"]["status"], "degraded")

    def test_mapping_healthy_false(self):
        registry = HealthRegistry()
        registry.register("a", lambda: {"healthy": False})
        self.assertEqual(registry.check_all()["checks"]["a"]["status"], "down")

    def test_mapping_ok_true(self):
        registry = HealthRegistry()
        registry.register("a", lambda: {"ok": True})
        self.assertEqual(registry.check_all()["checks"]["a"]["status"], "up")

    def test_mapping_message_and_details(self):
        registry = HealthRegistry()
        registry.register(
            "a",
            lambda: {"status": "up", "message": "fine", "details": {"latency": 2}},
        )
        result = registry.check_all()["checks"]["a"]
        self.assertEqual(result["message"], "fine")
        self.assertEqual(result["details"], {"latency": 2})

    def test_mapping_extra_fields_become_details(self):
        registry = HealthRegistry()
        registry.register("a", lambda: {"status": "up", "pool": 4})
        self.assertEqual(registry.check_all()["checks"]["a"]["details"], {"pool": 4})

    def test_invalid_status_becomes_down(self):
        registry = HealthRegistry()
        registry.register("a", lambda: {"status": "confused"})
        result = registry.check_all()["checks"]["a"]
        self.assertEqual(result["status"], "down")
        self.assertIn("HealthValidationError", result["message"])

    def test_unsupported_result_becomes_down(self):
        registry = HealthRegistry()
        registry.register("a", lambda: 42)
        result = registry.check_all()["checks"]["a"]
        self.assertEqual(result["status"], "down")
        self.assertIn("unsupported result type", result["message"])

    def test_register_invalid_kind(self):
        registry = HealthRegistry()
        with self.assertRaises(HealthValidationError):
            registry.register("a", lambda: True, kind="other")

    def test_register_duplicate_name(self):
        registry = HealthRegistry()
        registry.register("a", lambda: True)
        with self.assertRaises(DuplicateHealthCheckError):
            registry.register("a", lambda: True)

    def test_register_invalid_name(self):
        registry = HealthRegistry()
        with self.assertRaises(HealthValidationError):
            registry.register(" ", lambda: True)

    def test_register_noncallable_check(self):
        registry = HealthRegistry()
        with self.assertRaises(HealthValidationError):
            registry.register("a", True)  # type: ignore[arg-type]

    def test_invalid_cache_ttl(self):
        with self.assertRaises(HealthValidationError):
            HealthRegistry(cache_ttl=-1)

    def test_invalid_cache_ttl_nan(self):
        with self.assertRaises(HealthValidationError):
            HealthRegistry(cache_ttl=math.nan)

    def test_invalid_clock(self):
        with self.assertRaises(HealthValidationError):
            HealthRegistry(clock=object())  # type: ignore[arg-type]

    def test_clock_nonfinite(self):
        registry = HealthRegistry(clock=lambda: math.inf)
        with self.assertRaises(HealthValidationError):
            registry.check_all()

    def test_cache_reuses_result(self):
        clock = _Clock(10.0)
        calls = []

        def check():
            calls.append(1)
            return True

        registry = HealthRegistry(cache_ttl=5.0, clock=clock)
        registry.register("a", check)
        first = registry.check_all()
        self.assertFalse(first["checks"]["a"]["cached"])
        self.assertEqual(len(calls), 1)
        clock.value = 14.9
        second = registry.check_all()
        self.assertTrue(second["checks"]["a"]["cached"])
        self.assertEqual(second["checks"]["a"]["checked_at"], 10.0)
        self.assertEqual(second["checked_at"], 14.9)
        self.assertEqual(len(calls), 1)

    def test_cache_expires_at_ttl_boundary(self):
        clock = _Clock(10.0)
        calls = []

        def check():
            calls.append(1)
            return True

        registry = HealthRegistry(cache_ttl=5.0, clock=clock)
        registry.register("a", check)
        registry.check_all()
        clock.value = 15.0
        second = registry.check_all()
        self.assertFalse(second["checks"]["a"]["cached"])
        self.assertEqual(len(calls), 2)

    def test_ttl_zero_never_caches(self):
        clock = _Clock(10.0)
        calls = []

        def check():
            calls.append(1)
            return True

        registry = HealthRegistry(cache_ttl=0.0, clock=clock)
        registry.register("a", check)
        registry.check_all()
        registry.check_all()
        self.assertEqual(len(calls), 2)

    def test_refresh_bypasses_cache(self):
        clock = _Clock(10.0)
        calls = []

        def check():
            calls.append(1)
            return True

        registry = HealthRegistry(cache_ttl=5.0, clock=clock)
        registry.register("a", check)
        registry.check_all()
        result = registry.check_all(refresh=True)
        self.assertFalse(result["checks"]["a"]["cached"])
        self.assertEqual(len(calls), 2)

    def test_cache_is_independent_per_check(self):
        clock = _Clock(10.0)
        calls = {"a": 0, "b": 0}

        def check_a():
            calls["a"] += 1
            return True

        def check_b():
            calls["b"] += 1
            return True

        registry = HealthRegistry(cache_ttl=5.0, clock=clock)
        registry.register("a", check_a)
        registry.check_all()
        clock.value = 12.0
        registry.register("b", check_b)
        registry.check_all()
        self.assertEqual(calls, {"a": 1, "b": 1})
        clock.value = 16.0
        report = registry.check_all()
        self.assertFalse(report["checks"]["a"]["cached"])
        self.assertTrue(report["checks"]["b"]["cached"])
        self.assertEqual(calls, {"a": 2, "b": 1})

    def test_to_dict_has_report_structure(self):
        registry = HealthRegistry(clock=_Clock(10.0))
        registry.register("a", lambda: True)
        report = registry.to_dict()
        self.assertEqual(set(report), {"status", "checks", "summary", "checked_at"})
        self.assertIn("a", report["checks"])

    def test_filter_readiness(self):
        registry = HealthRegistry()
        registry.register("r", lambda: False, kind="readiness")
        registry.register("l", lambda: True, kind="liveness")
        report = registry.check_all("readiness")
        self.assertEqual(report["status"], "down")
        self.assertEqual(list(report["checks"]), ["r"])

    def test_filter_liveness(self):
        registry = HealthRegistry()
        registry.register("r", lambda: False, kind="readiness")
        registry.register("l", lambda: True, kind="liveness")
        report = registry.check_all("liveness")
        self.assertEqual(report["status"], "up")
        self.assertEqual(list(report["checks"]), ["l"])

    def test_readiness_and_liveness_helpers(self):
        registry = HealthRegistry()
        registry.register("r", lambda: True, kind="readiness")
        registry.register("l", lambda: False, kind="liveness")
        self.assertEqual(registry.check_readiness()["status"], "up")
        self.assertEqual(registry.check_liveness()["status"], "down")

    def test_unregister_clears_cache(self):
        clock = _Clock(10.0)
        calls = []

        def check():
            calls.append(1)
            return True

        registry = HealthRegistry(cache_ttl=5.0, clock=clock)
        registry.register("a", check)
        registry.check_all()
        self.assertTrue(registry.unregister("a"))
        self.assertFalse(registry.unregister("a"))
        registry.register("a", check)
        registry.check_all()
        self.assertEqual(len(calls), 2)

    def test_clear_removes_checks_and_cache(self):
        registry = HealthRegistry()
        registry.register("a", lambda: True)
        registry.clear()
        self.assertEqual(len(registry), 0)
        self.assertNotIn("a", registry)
        self.assertEqual(registry.check_all()["status"], "up")

    def test_names_contains_and_len(self):
        registry = HealthRegistry()
        registry.register("b", lambda: True)
        registry.register("a", lambda: True)
        self.assertEqual(registry.names(), ("a", "b"))
        self.assertIn("a", registry)
        self.assertNotIn(1, registry)
        self.assertEqual(len(registry), 2)

    def test_register_returns_check_callable(self):
        registry = HealthRegistry()
        check = lambda: True
        self.assertIs(registry.register("a", check), check)

    def test_ttl_keyword_aliases(self):
        self.assertEqual(HealthRegistry(ttl=3).cache_ttl, 3.0)
        self.assertEqual(HealthRegistry(ttl_seconds=4).cache_ttl, 4.0)

    def test_ttl_alias_conflicts(self):
        with self.assertRaises(HealthValidationError):
            HealthRegistry(cache_ttl=2, ttl=3)
        with self.assertRaises(HealthValidationError):
            HealthRegistry(ttl=3, ttl_seconds=4)

    def test_cached_result_mutation_is_isolated(self):
        registry = HealthRegistry(
            cache_ttl=5.0,
            clock=_Clock(10.0),
        )
        registry.register(
            "a",
            lambda: {"status": "up", "details": {"x": 1}},
        )
        first = registry.check_all()
        first["checks"]["a"]["details"]["x"] = 99
        second = registry.check_all()
        self.assertEqual(second["checks"]["a"]["details"]["x"], 1)

    def test_check_all_invalid_kind(self):
        with self.assertRaises(HealthValidationError):
            HealthRegistry().check_all("startup")

    def test_summary_counts(self):
        registry = HealthRegistry()
        registry.register("a", lambda: True)
        registry.register("b", lambda: {"status": "degraded"})
        registry.register("c", lambda: False)
        report = registry.check_all()
        self.assertEqual(report["summary"], {"total": 3, "up": 1, "degraded": 1, "down": 1})


if __name__ == "__main__":
    unittest.main()
