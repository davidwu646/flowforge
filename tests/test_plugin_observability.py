"""Tests for plugin metrics, structured event logs, and Prometheus export."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from threading import Thread
from typing import Any

from flowforge.plugins import (
    PluginEvent,
    PluginEventLog,
    PluginMetrics,
    export_prometheus,
)


class FixedClock:
    def __init__(self, *timestamps: Any) -> None:
        self._timestamps = list(timestamps)
        self._last = timestamps[-1]

    def __call__(self) -> Any:
        if self._timestamps:
            self._last = self._timestamps.pop(0)
        return self._last


class PluginMetricsTests(unittest.TestCase):
    """Behavioral tests for ``PluginMetrics``."""

    def test_increment_tracks_each_plugin_and_metric(self) -> None:
        metrics = PluginMetrics()

        self.assertEqual(metrics.increment("alpha", "runs"), 1)
        self.assertEqual(metrics.increment("alpha", "runs", 2), 3)
        self.assertEqual(metrics.increment("beta", "runs", 4), 4)

        snapshot = metrics.snapshot()
        self.assertEqual(snapshot["alpha"]["counters"]["runs"], 3)
        self.assertEqual(snapshot["beta"]["counters"]["runs"], 4)

    def test_increment_rejects_invalid_inputs(self) -> None:
        metrics = PluginMetrics()

        with self.assertRaises(TypeError):
            metrics.increment(42, "runs")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            metrics.increment("alpha", " ")
        with self.assertRaises(TypeError):
            metrics.increment("alpha", "runs", True)
        with self.assertRaises(ValueError):
            metrics.increment("alpha", "runs", -1)
        with self.assertRaises(ValueError):
            metrics.increment("alpha", "runs", float("nan"))
        with self.assertRaises(ValueError):
            metrics.increment("alpha", "runs", float("inf"))

    def test_record_duration_computes_count_total_avg_and_max(self) -> None:
        metrics = PluginMetrics()

        metrics.record_duration("alpha", "load", 10)
        metrics.record_duration("alpha", "load", 30)
        metrics.record_duration("alpha", "load", 20)
        metrics.record_duration("alpha", "save", 5)

        durations = metrics.snapshot()["alpha"]["durations"]
        self.assertEqual(
            durations["load"],
            {"count": 3, "total": 60.0, "avg": 20.0, "max": 30.0},
        )
        self.assertEqual(
            durations["save"],
            {"count": 1, "total": 5.0, "avg": 5.0, "max": 5.0},
        )

    def test_record_duration_rejects_invalid_inputs(self) -> None:
        metrics = PluginMetrics()

        with self.assertRaises(ValueError):
            metrics.record_duration("alpha", "load", -0.1)
        with self.assertRaises(ValueError):
            metrics.record_duration("alpha", "load", float("nan"))
        with self.assertRaises(ValueError):
            metrics.record_duration("alpha", "load", float("inf"))
        with self.assertRaises(TypeError):
            metrics.record_duration("alpha", "load", True)
        with self.assertRaises(ValueError):
            metrics.record_duration("alpha", "", 1.0)

    def test_record_error_tracks_distribution_and_returns_count(self) -> None:
        metrics = PluginMetrics()

        self.assertEqual(metrics.record_error("alpha", "ValueError"), 1)
        self.assertEqual(metrics.record_error("alpha", "ValueError"), 2)
        self.assertEqual(metrics.record_error("alpha", "TimeoutError"), 1)

        snapshot = metrics.snapshot()
        self.assertEqual(
            snapshot["alpha"]["errors"],
            {"TimeoutError": 1, "ValueError": 2},
        )

    def test_snapshot_is_read_only_isolated_and_json_compatible(self) -> None:
        metrics = PluginMetrics()
        metrics.increment("alpha", "runs", 2)
        metrics.record_error("alpha", "ValueError")
        metrics.record_duration("alpha", "load", 10)

        snapshot = metrics.snapshot()
        self.assertIsInstance(snapshot, dict)
        self.assertEqual(json.loads(json.dumps(snapshot))["alpha"]["counters"]["runs"], 2)
        with self.assertRaises(TypeError):
            snapshot["alpha"]["counters"]["runs"] = 99
        with self.assertRaises(TypeError):
            snapshot.clear()

        metrics.increment("alpha", "runs", 5)
        self.assertEqual(snapshot["alpha"]["counters"]["runs"], 2)

    def test_snapshot_is_sorted_and_includes_empty_sections(self) -> None:
        metrics = PluginMetrics()
        metrics.record_error("zeta", "RuntimeError")
        metrics.increment("alpha", "runs")

        snapshot = metrics.snapshot()
        self.assertEqual(list(snapshot), ["alpha", "zeta"])
        self.assertEqual(
            snapshot["alpha"],
            {"counters": {"runs": 1}, "errors": {}, "durations": {}},
        )

    def test_metrics_are_thread_safe(self) -> None:
        metrics = PluginMetrics()
        worker_count = 8
        increments_per_worker = 250
        workers = [
            Thread(
                target=self._record_metric_batch,
                args=(metrics, increments_per_worker),
            )
            for _ in range(worker_count)
        ]

        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

        snapshot = metrics.snapshot()["alpha"]
        self.assertEqual(
            snapshot["counters"]["runs"],
            worker_count * increments_per_worker,
        )
        self.assertEqual(
            snapshot["errors"]["RuntimeError"],
            worker_count,
        )
        self.assertEqual(
            snapshot["durations"]["execute"],
            {
                "count": worker_count,
                "total": float(worker_count * 5),
                "avg": 5.0,
                "max": 5.0,
            },
        )

    def _record_metric_batch(
        self,
        metrics: PluginMetrics,
        increments: int,
    ) -> None:
        for _ in range(increments):
            metrics.increment("alpha", "runs")
        metrics.record_error("alpha", "RuntimeError")
        metrics.record_duration("alpha", "execute", 5)


class PluginEventLogTests(unittest.TestCase):
    """Behavioral tests for ``PluginEventLog`` and secret redaction."""

    def test_append_uses_injected_clock_and_returns_structured_event(self) -> None:
        timestamp = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        log = PluginEventLog(clock=FixedClock(timestamp))

        event = log.append("alpha", "INFO", "loaded", {"count": 2})

        self.assertIsInstance(event, dict)
        self.assertIsInstance(event, PluginEvent)
        self.assertEqual(event.timestamp, timestamp)
        self.assertEqual(event.plugin, "alpha")
        self.assertEqual(event.level, "INFO")
        self.assertEqual(event.message, "loaded")
        self.assertEqual(event["fields"], {"count": 2})

    def test_ring_buffer_drops_oldest_events_and_counts_dropped(self) -> None:
        log = PluginEventLog(capacity=2, clock=FixedClock("t1", "t2", "t3"))

        log.append("alpha", "info", "one", {})
        log.append("alpha", "info", "two", {})
        log.append("alpha", "info", "three", {})

        self.assertEqual(log.capacity, 2)
        self.assertEqual(log.max_events, 2)
        self.assertEqual(log.maxlen, 2)
        self.assertEqual(len(log), 2)
        self.assertEqual(log.dropped, 1)
        self.assertEqual(log.dropped_count, 1)
        self.assertEqual(
            [event.message for event in log.query()],
            ["two", "three"],
        )

    def test_query_filters_by_plugin_and_level_case_insensitively(self) -> None:
        log = PluginEventLog(clock=FixedClock("t1", "t2", "t3", "t4"))
        log.append("alpha", "INFO", "alpha info", {})
        log.append("alpha", "error", "alpha error", {})
        log.append("beta", "ERROR", "beta error", {})
        log.append("beta", "debug", "beta debug", {})

        self.assertEqual(
            [event.message for event in log.query(plugin="alpha")],
            ["alpha info", "alpha error"],
        )
        self.assertEqual(
            [event.message for event in log.query(level="ERROR")],
            ["alpha error", "beta error"],
        )
        self.assertEqual(
            [
                event.message
                for event in log.query(plugin="alpha", level="error")
            ],
            ["alpha error"],
        )
        self.assertEqual(
            [event.message for event in log.filter(plugin="beta")],
            ["beta error", "beta debug"],
        )

    def test_append_redacts_sensitive_keys_recursively(self) -> None:
        log = PluginEventLog(clock=FixedClock("t1"))
        original = {
            "password": "hunter2",
            "API_KEY": "key-value",
            "author": "flowforge",
            "nested": {
                "client_secret": "s3cr3t",
                "access_token": "token-value",
                "Authorization": "Bearer abc",
                "items": [{"apiKey": "nested-key", "name": "safe"}],
            },
        }

        event = log.append("alpha", "info", "config", original)
        fields = event.fields

        self.assertEqual(fields["password"], "***")
        self.assertEqual(fields["API_KEY"], "***")
        self.assertEqual(fields["author"], "flowforge")
        self.assertEqual(fields["nested"]["client_secret"], "***")
        self.assertEqual(fields["nested"]["access_token"], "***")
        self.assertEqual(fields["nested"]["Authorization"], "***")
        self.assertEqual(fields["nested"]["items"][0]["apiKey"], "***")
        self.assertEqual(fields["nested"]["items"][0]["name"], "safe")
        self.assertEqual(original["password"], "hunter2")

    def test_event_fields_are_frozen_and_isolated_from_caller_mutation(self) -> None:
        log = PluginEventLog(clock=FixedClock("t1"))
        fields = {"metadata": {"tags": ["one", "two"]}}
        event = log.append("alpha", "info", "started", fields)

        fields["metadata"]["tags"].append("three")
        self.assertEqual(
            event.fields["metadata"]["tags"],
            ["one", "two"],
        )
        with self.assertRaises(TypeError):
            event.fields["new"] = "value"
        with self.assertRaises(TypeError):
            event.fields["metadata"]["tags"].append("three")

    def test_append_without_fields_uses_empty_mapping(self) -> None:
        log = PluginEventLog(clock=FixedClock("t1"))
        event = log.append("alpha", "info", "started")

        self.assertEqual(event.fields, {})

    def test_event_log_validates_construction_and_append_inputs(self) -> None:
        with self.assertRaises(ValueError):
            PluginEventLog(max_events=0)
        with self.assertRaises(TypeError):
            PluginEventLog(max_events=True)
        with self.assertRaises(TypeError):
            PluginEventLog(clock=object())  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            PluginEventLog(capacity=2, maxlen=2)

        log = PluginEventLog(clock=FixedClock("t1"))
        with self.assertRaises(ValueError):
            log.append(" ", "info", "message", {})
        with self.assertRaises(ValueError):
            log.append("alpha", "", "message", {})
        with self.assertRaises(TypeError):
            log.append("alpha", "info", 42, {})  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            log.append("alpha", "info", "message", ["bad"])  # type: ignore[arg-type]

    def test_event_log_accepts_capacity_aliases_and_clock_now_object(self) -> None:
        timestamp = datetime(2026, 5, 6, tzinfo=timezone.utc)

        class ClockObject:
            def now(self) -> datetime:
                return timestamp

        log = PluginEventLog(max_entries=3, clock=ClockObject())
        event = log.append("alpha", "info", "message", {})

        self.assertEqual(log.capacity, 3)
        self.assertEqual(event.timestamp, timestamp)


class PrometheusExportTests(unittest.TestCase):
    """Behavioral tests for ``export_prometheus``."""

    def test_export_normalizes_metric_names_and_renders_headers(self) -> None:
        metrics = PluginMetrics()
        metrics.increment("alpha", "API Calls", 2)
        metrics.increment("alpha", "already_total", 3)
        metrics.increment("alpha", "123-requests!", 4)

        rendered = export_prometheus(metrics.snapshot())

        self.assertTrue(rendered.endswith("\n"))
        self.assertIn("# HELP flowforge_plugin_api_calls_total Plugin counter for API Calls.", rendered)
        self.assertIn("# TYPE flowforge_plugin_api_calls_total counter", rendered)
        self.assertIn('flowforge_plugin_api_calls_total{plugin="alpha"} 2', rendered)
        self.assertIn("# TYPE flowforge_plugin_already_total counter", rendered)
        self.assertIn('flowforge_plugin_already_total{plugin="alpha"} 3', rendered)
        self.assertIn("# TYPE flowforge_plugin_123_requests_total counter", rendered)
        self.assertIn('flowforge_plugin_123_requests_total{plugin="alpha"} 4', rendered)

    def test_export_escapes_plugin_label_values(self) -> None:
        metrics = PluginMetrics()
        plugin = 'demo"plugin\\path\nnext'
        metrics.increment(plugin, "runs")

        rendered = export_prometheus(metrics.snapshot())

        self.assertIn(
            'flowforge_plugin_runs_total{plugin="demo\\"plugin\\\\path\\nnext"} 1',
            rendered,
        )

    def test_export_renders_errors_and_duration_statistics(self) -> None:
        metrics = PluginMetrics()
        metrics.record_error("alpha", "ValueError")
        metrics.record_error("alpha", "ValueError")
        metrics.record_error("beta", 'Time"out\nError')
        metrics.record_duration("alpha", "run", 10)
        metrics.record_duration("alpha", "run", 30)
        metrics.record_duration("beta", "run", 5)

        rendered = export_prometheus(metrics.snapshot())

        self.assertIn("# HELP flowforge_plugin_errors_total Plugin error counts by error type.", rendered)
        self.assertIn("# TYPE flowforge_plugin_errors_total counter", rendered)
        self.assertIn(
            'flowforge_plugin_errors_total{plugin="alpha",error_type="ValueError"} 2',
            rendered,
        )
        self.assertIn(
            'flowforge_plugin_errors_total{plugin="beta",error_type="Time\\"out\\nError"} 1',
            rendered,
        )
        self.assertIn("# TYPE flowforge_plugin_duration_ms summary", rendered)
        self.assertIn(
            'flowforge_plugin_duration_ms_sum{plugin="alpha",operation="run"} 40.0',
            rendered,
        )
        self.assertIn(
            'flowforge_plugin_duration_ms_count{plugin="alpha",operation="run"} 2',
            rendered,
        )
        self.assertIn("# TYPE flowforge_plugin_duration_ms_avg gauge", rendered)
        self.assertIn(
            'flowforge_plugin_duration_ms_avg{plugin="alpha",operation="run"} 20.0',
            rendered,
        )
        self.assertIn("# TYPE flowforge_plugin_duration_ms_max gauge", rendered)
        self.assertIn(
            'flowforge_plugin_duration_ms_max{plugin="alpha",operation="run"} 30.0',
            rendered,
        )

    def test_export_combines_metrics_that_normalize_to_same_name(self) -> None:
        metrics = PluginMetrics()
        metrics.increment("alpha", "api-calls", 2)
        metrics.increment("alpha", "api_calls", 3)

        rendered = export_prometheus(metrics.snapshot())

        self.assertEqual(
            rendered.count("# TYPE flowforge_plugin_api_calls_total counter"),
            1,
        )
        self.assertIn(
            'flowforge_plugin_api_calls_total{plugin="alpha"} 5',
            rendered,
        )

    def test_export_empty_snapshot_and_invalid_snapshot_validation(self) -> None:
        self.assertEqual(export_prometheus({}), "")
        with self.assertRaises(TypeError):
            export_prometheus([])  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            export_prometheus({"alpha": []})  # type: ignore[dict-item]
        with self.assertRaises(TypeError):
            export_prometheus({"alpha": {"counters": []}})


if __name__ == "__main__":
    unittest.main()
