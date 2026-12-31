import math
import unittest

import flowforge.metrics as metrics
from flowforge.metrics.errors import (
    CardinalityLimitError,
    DuplicateMetricError,
    MetricNotFoundError,
    MetricValidationError,
)
from flowforge.metrics.registry import (
    Counter,
    Gauge,
    Histogram,
    Info,
    MetricRegistry,
    Summary,
    estimate_histogram_quantile,
    estimate_summary_quantile,
    histogram_quantile,
    summary_quantile,
)


class _Clock:
    def __init__(self, value=0.0):
        self.value = float(value)

    def __call__(self):
        return self.value


class MetricRegistryTests(unittest.TestCase):
    def test_public_api_exports_registry_types(self):
        for name in ("MetricRegistry", "Counter", "Gauge", "Histogram", "Summary", "Info", "Enum"):
            self.assertTrue(hasattr(metrics, name), name)

    def test_public_api_exports_exposition_and_health(self):
        for name in ("Sample", "render_exposition", "parse_exposition", "HealthRegistry"):
            self.assertTrue(hasattr(metrics, name), name)

    def test_counter_inc_default(self):
        counter = Counter("requests_total")
        self.assertEqual(counter.inc(), 1.0)
        self.assertEqual(counter.value(), 1.0)

    def test_counter_inc_amount(self):
        counter = Counter("requests_total")
        self.assertEqual(counter.inc(2.5), 2.5)
        self.assertEqual(counter.inc(1.5), 4.0)

    def test_counter_labeled_inc(self):
        counter = Counter("requests_total", label_names=["route"])
        child = counter.labels(route="home")
        self.assertEqual(child.inc(2), 2.0)
        self.assertEqual(counter.value({"route": "home"}), 2.0)

    def test_counter_labels_cache(self):
        counter = Counter("requests_total", label_names=["route"])
        first = counter.labels(route="home")
        second = counter.labels({"route": "home"})
        self.assertIs(first, second)

    def test_counter_rejects_negative(self):
        counter = Counter("requests_total")
        with self.assertRaises(MetricValidationError):
            counter.inc(-1)

    def test_counter_rejects_nonfinite(self):
        counter = Counter("requests_total")
        with self.assertRaises(MetricValidationError):
            counter.inc(math.nan)

    def test_counter_clear_keeps_child(self):
        counter = Counter("requests_total", label_names=["route"])
        child = counter.labels(route="home")
        child.inc(3)
        counter.clear()
        self.assertEqual(child.value(), 0.0)
        self.assertEqual(child.inc(), 1.0)

    def test_counter_timestamp_rendered(self):
        registry = MetricRegistry()
        counter = registry.counter("events_total", "Events")
        counter.inc(2, timestamp=123.5)
        text = registry.render_prometheus(include_timestamps=True)
        self.assertIn("events_total 2.0 123.5", text)

    def test_gauge_set(self):
        gauge = Gauge("temperature")
        self.assertEqual(gauge.set(12.5), 12.5)
        self.assertEqual(gauge.value(), 12.5)

    def test_gauge_inc_dec(self):
        gauge = Gauge("temperature")
        self.assertEqual(gauge.inc(3), 3.0)
        self.assertEqual(gauge.dec(1.25), 1.75)

    def test_gauge_set_to_current_time(self):
        clock = _Clock(42.0)
        gauge = Gauge("last_seen", clock=clock)
        self.assertEqual(gauge.set_to_current_time(), 42.0)
        self.assertEqual(gauge.value(), 42.0)

    def test_gauge_labeled_set(self):
        gauge = Gauge("temperature", label_names=["zone"])
        self.assertEqual(gauge.set(7.0, {"zone": "a"}), 7.0)
        self.assertEqual(gauge.labels(zone="a").value(), 7.0)

    def test_gauge_labeled_timestamp(self):
        registry = MetricRegistry()
        gauge = registry.gauge("temperature", label_names=["zone"])
        gauge.labels(zone="a").set(3.0, timestamp=11.0)
        self.assertIn('temperature{zone="a"} 3.0 11.0', registry.render_prometheus(include_timestamps=True))

    def test_gauge_labeled_inc_dec_timestamp(self):
        registry = MetricRegistry()
        gauge = registry.gauge("temperature", label_names=["zone"])
        child = gauge.labels(zone="a")
        child.inc(2.0, timestamp=5.0)
        child.dec(0.5, timestamp=7.0)
        self.assertIn('temperature{zone="a"} 1.5 7.0', registry.render_prometheus(include_timestamps=True))

    def test_gauge_rejects_nonfinite(self):
        gauge = Gauge("temperature")
        with self.assertRaises(MetricValidationError):
            gauge.set(math.inf)

    def test_histogram_observe_default_buckets(self):
        histogram = Histogram("latency")
        histogram.observe(0.003)
        counts = histogram.bucket_counts()
        self.assertEqual(len(counts), len(Histogram("h2").buckets) + 1)
        self.assertEqual(counts[0], (0.005, 1))
        self.assertEqual(counts[-1], (math.inf, 1))

    def test_histogram_custom_buckets(self):
        histogram = Histogram("latency", buckets=[0.1, 1.0])
        histogram.observe(0.05)
        histogram.observe(0.5)
        self.assertEqual(
            histogram.bucket_counts(),
            ((0.1, 1), (1.0, 2), (math.inf, 2)),
        )

    def test_histogram_labeled_counts(self):
        histogram = Histogram("latency", label_names=["route"], buckets=[0.1, 1.0])
        child = histogram.labels(route="home")
        child.observe(0.05)
        self.assertEqual(child.count(), 1)
        self.assertEqual(child.bucket_counts()[0], (0.1, 1))

    def test_histogram_sum_and_count(self):
        histogram = Histogram("latency", buckets=[0.1, 1.0])
        histogram.observe(0.05)
        histogram.observe(0.8)
        self.assertEqual(histogram.count(), 2)
        self.assertAlmostEqual(histogram.sum(), 0.85)

    def test_histogram_quantile(self):
        histogram = Histogram("latency", buckets=[0.1, 1.0])
        histogram.observe(0.2)
        histogram.observe(0.8)
        self.assertAlmostEqual(histogram.p50(), 0.55)

    def test_histogram_rejects_unsorted_buckets(self):
        with self.assertRaises(MetricValidationError):
            Histogram("latency", buckets=[1.0, 0.1])

    def test_histogram_rejects_non_iterable_buckets(self):
        with self.assertRaises(MetricValidationError):
            Histogram("latency", buckets=1.0)  # type: ignore[arg-type]

    def test_histogram_rejects_infinite_bucket(self):
        with self.assertRaises(MetricValidationError):
            Histogram("latency", buckets=[0.1, math.inf])

    def test_histogram_rejects_infinite_observation(self):
        histogram = Histogram("latency")
        with self.assertRaises(MetricValidationError):
            histogram.observe(math.inf)

    def test_summary_observe_sum_count(self):
        summary = Summary("payload", quantiles=[0.5], window_seconds=None)
        summary.observe(2.0)
        summary.observe(4.0)
        self.assertEqual(summary.count(), 2)
        self.assertEqual(summary.sum(), 6.0)

    def test_summary_quantiles(self):
        summary = Summary("payload", quantiles=[0.5, 0.9], window_seconds=None)
        for value in (1.0, 2.0, 3.0):
            summary.observe(value)
        self.assertEqual(summary.quantiles(), {"0.5": 2.0, "0.9": 2.8})

    def test_summary_labeled(self):
        summary = Summary("payload", label_names=["kind"], quantiles=[0.5], window_seconds=None)
        child = summary.labels(kind="json")
        child.observe(5.0)
        self.assertEqual(child.count(), 1)
        self.assertEqual(child.quantile(0.5), 5.0)

    def test_summary_window_expires(self):
        clock = _Clock(100.0)
        summary = Summary("payload", quantiles=[0.5], window_seconds=10.0, clock=clock)
        summary.observe(3.0, timestamp=100.0)
        clock.value = 111.0
        self.assertEqual(summary.count(), 1)
        self.assertEqual(summary.active_sample_count(), 0)
        self.assertIsNone(summary.quantile(0.5))

    def test_summary_reservoir_replacement(self):
        summary = Summary(
            "payload",
            quantiles=[0.5],
            max_samples=2,
            window_seconds=None,
            random_source=lambda: 0.0,
        )
        for value in (1.0, 2.0, 3.0):
            summary.observe(value)
        self.assertEqual(summary.active_sample_count(), 2)
        self.assertEqual(summary.quantile(0.5), 2.5)

    def test_summary_rejects_invalid_quantiles(self):
        with self.assertRaises(MetricValidationError):
            Summary("payload", quantiles=[0.9, 0.5])

    def test_summary_rejects_invalid_window(self):
        with self.assertRaises(MetricValidationError):
            Summary("payload", window_seconds=0)

    def test_summary_rejects_invalid_random_source(self):
        summary = Summary(
            "payload",
            max_samples=1,
            window_seconds=None,
            random_source=lambda: "bad",
        )
        summary.observe(1.0)
        with self.assertRaises(MetricValidationError):
            summary.observe(2.0)

    def test_info_default_value(self):
        info = Info("build_info")
        self.assertEqual(info.set(), 1.0)
        self.assertEqual(info.value(), 1.0)

    def test_info_labeled_custom_value(self):
        info = Info("build_info", label_names=["version"])
        self.assertEqual(info.labels(version="1").set(value=2.5), 2.5)
        self.assertEqual(info.value({"version": "1"}), 2.5)

    def test_info_clear(self):
        info = Info("build_info")
        info.set()
        info.clear()
        self.assertEqual(info.value(), 0.0)

    def test_enum_set_state(self):
        enum = metrics.Enum("service_state", ["starting", "running"])
        self.assertIsNone(enum.state())
        self.assertEqual(enum.set("running"), "running")
        self.assertEqual(enum.state(), "running")

    def test_enum_exposes_all_states(self):
        registry = MetricRegistry()
        enum = registry.enum("service_state", ["starting", "running"])
        enum.set("running")
        text = registry.render_prometheus()
        self.assertIn('service_state{state="starting"} 0.0', text)
        self.assertIn('service_state{state="running"} 1.0', text)

    def test_enum_rejects_unknown_state(self):
        enum = metrics.Enum("service_state", ["starting", "running"])
        with self.assertRaises(MetricValidationError):
            enum.set("stopped")

    def test_enum_labeled(self):
        enum = metrics.Enum("service_state", ["a", "b"], label_names=["env"])
        child = enum.labels(env="prod")
        self.assertEqual(child.set("b"), "b")
        self.assertEqual(enum.state({"env": "prod"}), "b")

    def test_registry_duplicate_name(self):
        registry = MetricRegistry()
        registry.counter("same")
        with self.assertRaises(DuplicateMetricError):
            registry.gauge("same")

    def test_registry_unknown_metric(self):
        registry = MetricRegistry()
        with self.assertRaises(MetricNotFoundError):
            registry.get("missing")

    def test_registry_unregister_contains_len_names(self):
        registry = MetricRegistry()
        registry.counter("b")
        registry.gauge("a")
        self.assertEqual(registry.names(), ("a", "b"))
        self.assertIn("a", registry)
        self.assertEqual(len(registry), 2)
        self.assertTrue(registry.unregister("a"))
        self.assertFalse(registry.unregister("a"))
        self.assertEqual(registry.names(), ("b",))

    def test_registry_register_requires_metric(self):
        registry = MetricRegistry()
        with self.assertRaises(MetricValidationError):
            registry.register(object())  # type: ignore[arg-type]

    def test_registry_cardinality_limit(self):
        registry = MetricRegistry(max_series_per_metric=2)
        counter = registry.counter("requests_total")
        counter.inc(labels={"route": "a"})
        counter.inc(labels={"route": "b"})
        with self.assertRaises(CardinalityLimitError):
            counter.inc(labels={"route": "c"})

    def test_metric_requires_consistent_labels(self):
        counter = Counter("requests_total", label_names=["route"])
        with self.assertRaises(MetricValidationError):
            counter.inc()

    def test_metric_rejects_mismatched_labels(self):
        counter = Counter("requests_total", label_names=["route"])
        with self.assertRaises(MetricValidationError):
            counter.inc(labels={"other": "x"})

    def test_histogram_reserved_label(self):
        with self.assertRaises(MetricValidationError):
            Histogram("latency", label_names=["le"])

    def test_summary_reserved_label(self):
        with self.assertRaises(MetricValidationError):
            Summary("payload", label_names=["quantile"])

    def test_registry_snapshot(self):
        registry = MetricRegistry()
        counter = registry.counter("requests_total", "Requests")
        counter.inc(2)
        snapshot = registry.snapshot()
        self.assertEqual(snapshot["metrics"]["requests_total"]["type"], "counter")
        self.assertEqual(snapshot["metrics"]["requests_total"]["series"][0]["value"], 2.0)

    def test_registry_render_prometheus(self):
        registry = MetricRegistry()
        registry.counter("requests_total", "Requests").inc()
        text = registry.render_prometheus()
        self.assertIn("# TYPE requests_total counter", text)
        self.assertIn("requests_total 1.0", text)

    def test_invalid_metric_name(self):
        with self.assertRaises(MetricValidationError):
            Counter("bad-name")

    def test_duplicate_label_names(self):
        with self.assertRaises(MetricValidationError):
            Gauge("temperature", label_names=["zone", "zone"])

    def test_label_value_must_be_string(self):
        counter = Counter("requests_total")
        with self.assertRaises(MetricValidationError):
            counter.inc(labels={"route": 1})  # type: ignore[dict-item]

    def test_quantile_helpers(self):
        self.assertEqual(estimate_summary_quantile(0.5, [1, 2, 3]), 2.0)
        self.assertEqual(summary_quantile(1.0, [1, 2, 3]), 3.0)
        self.assertEqual(
            estimate_histogram_quantile(0.5, [(1.0, 0), (2.0, 2)]),
            1.5,
        )
        self.assertEqual(histogram_quantile(0.0, [(1.0, 1)]), 0.0)


if __name__ == "__main__":
    unittest.main()
