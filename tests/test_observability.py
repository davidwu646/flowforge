"""Standard-library tests for FlowForge observability primitives."""

from __future__ import annotations

import io
import json
import logging
import math
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from flowforge.observability import (
    CardinalityLimitError,
    DuplicateHealthCheckError,
    DuplicateMetricError,
    HealthCheck,
    HealthCheckOutcome,
    HealthCheckRegistry,
    HealthCheckValidationError,
    HealthStatus,
    JsonLogFormatter,
    MASKED_VALUE,
    MetricsRegistry,
    MetricsValidationError,
)


class MetricsRegistryTests(unittest.TestCase):
    def test_counter_increments_with_isolated_labels(self) -> None:
        registry = MetricsRegistry()
        counter = registry.counter(
            "http_requests_total",
            "Total HTTP requests",
            label_names=("method", "status"),
        )

        self.assertEqual(
            counter.inc(labels={"method": "GET", "status": "200"}),
            1.0,
        )
        self.assertEqual(
            counter.inc(2, labels={"status": "200", "method": "GET"}),
            3.0,
        )
        self.assertEqual(
            counter.inc(1.5, labels={"method": "GET", "status": "500"}),
            1.5,
        )

        snapshot = registry.snapshot()
        series = snapshot["counters"]["http_requests_total"]["series"]
        self.assertEqual(
            series,
            [
                {
                    "labels": {"method": "GET", "status": "200"},
                    "value": 3.0,
                },
                {
                    "labels": {"method": "GET", "status": "500"},
                    "value": 1.5,
                },
            ],
        )

    def test_counter_and_gauge_reject_invalid_values_and_labels(self) -> None:
        registry = MetricsRegistry()
        counter = registry.counter("jobs_total", label_names=("status",))
        gauge = registry.gauge("queue_depth", label_names=("queue",))

        for value in (-1, math.nan, math.inf, True, "1"):
            with self.subTest(value=value):
                with self.assertRaises(MetricsValidationError):
                    counter.inc(value, labels={"status": "ok"})  # type: ignore[arg-type]

        with self.assertRaises(MetricsValidationError):
            counter.inc(labels={"status": 200})  # type: ignore[dict-item]
        with self.assertRaises(MetricsValidationError):
            counter.inc(labels={})
        with self.assertRaises(MetricsValidationError):
            counter.inc(labels={"status": "ok", "extra": "x"})

        self.assertEqual(gauge.set(4, labels={"queue": "default"}), 4.0)
        self.assertEqual(gauge.inc(2, labels={"queue": "default"}), 6.0)
        self.assertEqual(gauge.dec(1.5, labels={"queue": "default"}), 4.5)
        self.assertEqual(gauge.set(-3, labels={"queue": "default"}), -3.0)

        with self.assertRaises(MetricsValidationError):
            gauge.inc(-1, labels={"queue": "default"})
        with self.assertRaises(MetricsValidationError):
            gauge.dec(-1, labels={"queue": "default"})
        with self.assertRaises(MetricsValidationError):
            gauge.set(math.inf, labels={"queue": "default"})

    def test_histogram_observations_have_cumulative_buckets_count_and_sum(self) -> None:
        registry = MetricsRegistry()
        histogram = registry.histogram(
            "request_duration_seconds",
            "Request duration",
            label_names=("route",),
            buckets=(0.1, 0.5, 1.0),
        )

        for observation in (0.05, 0.2, 0.75, 2.0):
            histogram.observe(observation, labels={"route": "/api"})

        sample = registry.snapshot()["histograms"]["request_duration_seconds"][
            "series"
        ][0]
        self.assertEqual(sample["labels"], {"route": "/api"})
        self.assertEqual(sample["count"], 4)
        self.assertAlmostEqual(sample["sum"], 3.0)
        self.assertEqual(
            sample["buckets"],
            [
                {"upper_bound": 0.1, "count": 1},
                {"upper_bound": 0.5, "count": 2},
                {"upper_bound": 1.0, "count": 3},
                {"upper_bound": "+Inf", "count": 4},
            ],
        )

    def test_histogram_rejects_invalid_buckets_and_observations(self) -> None:
        registry = MetricsRegistry()
        for buckets in ((), (0.5, 0.1), (0.1, 0.1), (0.1, math.inf), ("0.1",)):
            with self.subTest(buckets=buckets):
                with self.assertRaises(MetricsValidationError):
                    registry.histogram(
                        f"invalid_{abs(hash(buckets))}",
                        buckets=buckets,  # type: ignore[arg-type]
                    )

        histogram = registry.histogram("temperature", buckets=(-1.0, 0.0, 1.0))
        histogram.observe(-2.0)
        histogram.observe(0.0)
        with self.assertRaises(MetricsValidationError):
            histogram.observe(math.nan)
        with self.assertRaises(MetricsValidationError):
            histogram.observe(math.inf)

    def test_dynamic_labels_lock_schema_after_first_observation(self) -> None:
        registry = MetricsRegistry()
        counter = registry.counter("workflow_runs_total")

        counter.inc(labels={"status": "success"})
        counter.inc(labels={"status": "failure"})
        self.assertEqual(counter.label_names, ("status",))

        with self.assertRaises(MetricsValidationError):
            counter.inc(labels={"other": "value"})
        with self.assertRaises(MetricsValidationError):
            counter.inc()

    def test_cardinality_limit_rejects_only_new_label_combinations(self) -> None:
        registry = MetricsRegistry(max_series_per_metric=2)
        counter = registry.counter("auth_requests_total", label_names=("principal",))

        counter.inc(labels={"principal": "alice"})
        counter.inc(labels={"principal": "bob"})
        self.assertEqual(counter.inc(labels={"principal": "alice"}), 2.0)

        with self.assertRaises(CardinalityLimitError) as caught:
            counter.inc(labels={"principal": "carol"})
        self.assertEqual(caught.exception.metric_name, "auth_requests_total")
        self.assertEqual(caught.exception.limit, 2)
        self.assertEqual(caught.exception.code, "METRIC_CARDINALITY_LIMIT")

        series = registry.snapshot()["counters"]["auth_requests_total"]["series"]
        self.assertEqual(len(series), 2)
        self.assertEqual(counter.inc(labels={"principal": "bob"}), 2.0)

    def test_duplicate_and_invalid_metric_definitions_are_rejected(self) -> None:
        registry = MetricsRegistry()
        registry.counter("requests")

        with self.assertRaises(DuplicateMetricError):
            registry.gauge("requests")
        with self.assertRaises(MetricsValidationError):
            registry.counter("invalid metric")
        with self.assertRaises(MetricsValidationError):
            registry.counter("valid_name", label_names=("__reserved",))
        with self.assertRaises(MetricsValidationError):
            registry.counter("other_name", label_names=("tag", "tag"))
        with self.assertRaises(MetricsValidationError):
            registry.histogram("latency", label_names=("le",))

    def test_render_prometheus_headers_samples_and_escaping(self) -> None:
        registry = MetricsRegistry()
        counter = registry.counter(
            "http_requests_total",
            'Total "requests"\\path\nnext',
            label_names=("method", "note"),
        )
        counter.inc(
            2,
            labels={
                "method": "GET",
                "note": 'line "one" \\ two\nthree',
            },
        )
        gauge = registry.gauge("worker_count", "Active workers")
        gauge.set(3)
        histogram = registry.histogram(
            "request_seconds",
            "Request latency",
            label_names=("route",),
            buckets=(0.5, 1.0),
        )
        histogram.observe(0.25, labels={"route": "/api"})
        histogram.observe(2.0, labels={"route": "/api"})

        rendered = registry.render_prometheus()
        self.assertEqual(
            rendered.splitlines(),
            [
                '# HELP http_requests_total Total "requests"\\\\path\\nnext',
                "# TYPE http_requests_total counter",
                'http_requests_total{method="GET",note="line \\"one\\" \\\\ two\\nthree"} 2.0',
                "# HELP worker_count Active workers",
                "# TYPE worker_count gauge",
                "worker_count 3.0",
                "# HELP request_seconds Request latency",
                "# TYPE request_seconds histogram",
                'request_seconds_bucket{route="/api",le="0.5"} 1',
                'request_seconds_bucket{route="/api",le="1.0"} 1',
                'request_seconds_bucket{route="/api",le="+Inf"} 2',
                'request_seconds_sum{route="/api"} 2.25',
                'request_seconds_count{route="/api"} 2',
            ],
        )

    def test_snapshot_is_isolated_from_internal_state(self) -> None:
        registry = MetricsRegistry()
        counter = registry.counter("requests_total", label_names=("method",))
        counter.inc(labels={"method": "GET"})

        snapshot = registry.snapshot()
        snapshot["counters"]["requests_total"]["series"][0]["labels"]["method"] = (
            "MUTATED"
        )
        snapshot["counters"]["requests_total"]["series"][0]["value"] = 999.0

        fresh = registry.snapshot()
        self.assertEqual(
            fresh["counters"]["requests_total"]["series"][0],
            {"labels": {"method": "GET"}, "value": 1.0},
        )

    def test_concurrent_counter_increments_do_not_lose_updates(self) -> None:
        registry = MetricsRegistry()
        counter = registry.counter("events_total", label_names=("source",))
        workers = 8
        increments_per_worker = 1000

        def increment_many(_: int) -> None:
            for _ in range(increments_per_worker):
                counter.inc(labels={"source": "shared"})

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(increment_many, range(workers)))

        value = registry.snapshot()["counters"]["events_total"]["series"][0][
            "value"
        ]
        self.assertEqual(value, workers * increments_per_worker)


class HealthCheckTests(unittest.TestCase):
    def test_healthy_degraded_and_unhealthy_aggregation(self) -> None:
        registry = HealthCheckRegistry()
        self.assertIs(HealthCheck, HealthCheckRegistry)
        self.assertEqual(registry.run().overall, HealthStatus.HEALTHY)

        registry.register("database", lambda: True)
        registry.register(
            "cache",
            lambda: {"status": "degraded", "latency_ms": 25},
        )
        report = registry.run()

        self.assertEqual(report.overall, HealthStatus.DEGRADED)
        self.assertEqual(report.status, HealthStatus.DEGRADED)
        self.assertFalse(report.healthy)
        self.assertEqual([check.name for check in report.checks], ["database", "cache"])
        self.assertEqual(
            [check.status for check in report.checks],
            [HealthStatus.HEALTHY, HealthStatus.DEGRADED],
        )
        self.assertTrue(all(check.duration_ms >= 0 for check in report.checks))
        self.assertGreaterEqual(report.duration_ms, 0)

        registry.register("queue", lambda: False, replace=False)
        unhealthy = registry.run()
        self.assertEqual(unhealthy.overall, HealthStatus.UNHEALTHY)
        self.assertEqual(unhealthy.checks[-1].status, HealthStatus.UNHEALTHY)

    def test_exceptions_and_invalid_results_are_isolated(self) -> None:
        registry = HealthCheckRegistry()
        registry.register("ok", lambda: True)

        def explode() -> bool:
            raise RuntimeError("backend unavailable")

        registry.register("explodes", explode)
        registry.register("invalid", lambda: "not-a-valid-result")
        report = registry.run()

        self.assertEqual(report.overall, HealthStatus.UNHEALTHY)
        self.assertEqual(len(report.checks), 3)
        self.assertEqual(report.checks[0].status, HealthStatus.HEALTHY)
        self.assertEqual(report.checks[1].status, HealthStatus.UNHEALTHY)
        self.assertEqual(
            report.checks[1].error,
            "RuntimeError: backend unavailable",
        )
        self.assertEqual(report.checks[2].status, HealthStatus.UNHEALTHY)
        self.assertIn("HealthCheckValidationError", report.checks[2].error or "")
        self.assertGreaterEqual(report.checks[1].duration_ms, 0)

    def test_rich_outcomes_and_mapping_results(self) -> None:
        registry = HealthCheckRegistry()
        registry.register(
            "queue",
            lambda: HealthCheckOutcome("degraded", {"lag": 4}),
        )
        registry.register("disk", lambda: (True, {"free_gb": 10}))
        registry.register(
            "search",
            lambda: {"healthy": False, "reason": "connection refused"},
        )
        report = registry.run()

        self.assertEqual(report.overall, HealthStatus.UNHEALTHY)
        self.assertEqual(report.checks[0].detail, {"lag": 4})
        self.assertEqual(report.checks[1].detail, {"free_gb": 10})
        self.assertEqual(report.checks[2].status, HealthStatus.UNHEALTHY)
        self.assertEqual(
            report.checks[2].detail,
            {"healthy": False, "reason": "connection refused"},
        )

        serialized = report.to_dict()
        self.assertEqual(serialized["overall"], "unhealthy")
        self.assertEqual(serialized["status"], "unhealthy")
        self.assertEqual(serialized["checks"][0]["status"], "degraded")

    def test_registration_validation_replace_unregister_and_clear(self) -> None:
        registry = HealthCheckRegistry()
        registry.register("first", lambda: True)

        with self.assertRaises(DuplicateHealthCheckError):
            registry.register("first", lambda: False)
        with self.assertRaises(HealthCheckValidationError):
            registry.register("", lambda: True)
        with self.assertRaises(HealthCheckValidationError):
            registry.register("not-callable", True)  # type: ignore[arg-type]

        registry.register("first", lambda: False, replace=True)
        self.assertEqual(registry.run().overall, HealthStatus.UNHEALTHY)
        self.assertEqual(registry.names(), ("first",))
        self.assertTrue(registry.unregister("first"))
        self.assertFalse(registry.unregister("first"))

        registry.register("second", lambda: True)
        registry.clear()
        self.assertEqual(len(registry), 0)


class JsonLogFormatterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger("flowforge.tests.observability")
        self.logger.handlers.clear()
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)
        self.stream = io.StringIO()
        handler = logging.StreamHandler(self.stream)
        handler.setFormatter(JsonLogFormatter())
        self.logger.addHandler(handler)
        self.addCleanup(self.logger.removeHandler, handler)

    def test_outputs_single_line_json_with_core_and_extra_fields(self) -> None:
        self.logger.info(
            "processed %s",
            "workflow",
            extra={"request_id": "req-1", "duration_ms": 12.5},
        )
        lines = self.stream.getvalue().splitlines()

        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertEqual(payload["level"], "INFO")
        self.assertEqual(payload["logger"], "flowforge.tests.observability")
        self.assertEqual(payload["message"], "processed workflow")
        self.assertEqual(payload["request_id"], "req-1")
        self.assertEqual(payload["duration_ms"], 12.5)
        parsed_timestamp = datetime.fromisoformat(
            payload["timestamp"].replace("Z", "+00:00")
        )
        self.assertIsNotNone(parsed_timestamp.tzinfo)

    def test_recursively_redacts_sensitive_keys_without_mutating_extra(self) -> None:
        metadata = {
            "db_password": "PASSWORD-SECRET",
            "nested": {
                "access_token": "TOKEN-SECRET",
                "clientSecret": "CLIENT-SECRET",
                "Authorization": "AUTH-SECRET",
                "safe": "visible",
            },
            "items": [
                {"api-key": "API-SECRET", "credentials": "CRED-SECRET"},
            ],
        }
        self.logger.info(
            "line one\nline two",
            extra={"metadata": metadata, "level": "SHOULD-NOT-OVERRIDE"},
        )

        rendered = self.stream.getvalue()
        self.assertEqual(len(rendered.splitlines()), 1)
        payload = json.loads(rendered)
        redacted_metadata = payload["metadata"]

        self.assertEqual(payload["level"], "INFO")
        self.assertEqual(payload["message"], "line one\nline two")
        self.assertEqual(redacted_metadata["db_password"], MASKED_VALUE)
        self.assertEqual(redacted_metadata["nested"]["access_token"], MASKED_VALUE)
        self.assertEqual(redacted_metadata["nested"]["clientSecret"], MASKED_VALUE)
        self.assertEqual(redacted_metadata["nested"]["Authorization"], MASKED_VALUE)
        self.assertEqual(redacted_metadata["nested"]["safe"], "visible")
        self.assertEqual(redacted_metadata["items"][0]["api-key"], MASKED_VALUE)
        self.assertEqual(redacted_metadata["items"][0]["credentials"], MASKED_VALUE)
        for secret in (
            "PASSWORD-SECRET",
            "TOKEN-SECRET",
            "CLIENT-SECRET",
            "AUTH-SECRET",
            "API-SECRET",
            "CRED-SECRET",
        ):
            self.assertNotIn(secret, rendered)

        self.assertEqual(metadata["db_password"], "PASSWORD-SECRET")
        self.assertEqual(
            metadata["nested"]["access_token"],
            "TOKEN-SECRET",
        )

    def test_formatter_is_a_logging_formatter_subclass(self) -> None:
        self.assertIsInstance(JsonLogFormatter(), logging.Formatter)


if __name__ == "__main__":
    unittest.main()
