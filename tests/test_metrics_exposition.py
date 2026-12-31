import math
import unittest

from flowforge.metrics import MetricRegistry
from flowforge.metrics.errors import ExpositionParseError, MetricValidationError
from flowforge.metrics.exposition import Sample, parse_exposition, render_exposition


class ExpositionRenderTests(unittest.TestCase):
    def test_render_counter(self):
        registry = MetricRegistry()
        registry.counter("requests_total", "Total requests").inc(2)
        self.assertEqual(
            render_exposition(registry),
            "# HELP requests_total Total requests\n"
            "# TYPE requests_total counter\n"
            "requests_total 2.0\n",
        )

    def test_render_gauge(self):
        registry = MetricRegistry()
        registry.gauge("temperature", "Current temperature").set(12.5)
        text = render_exposition(registry)
        self.assertIn("# HELP temperature Current temperature", text)
        self.assertIn("# TYPE temperature gauge", text)
        self.assertIn("temperature 12.5", text)

    def test_render_histogram_golden(self):
        registry = MetricRegistry()
        histogram = registry.histogram(
            "latency_seconds",
            "Latency",
            label_names=["route"],
            buckets=[0.1, 1.0],
        )
        histogram.labels(route="home").observe(0.05)
        histogram.labels(route="home").observe(0.5)
        expected = (
            "# HELP latency_seconds Latency\n"
            "# TYPE latency_seconds histogram\n"
            'latency_seconds_bucket{route="home",le="0.1"} 1.0\n'
            'latency_seconds_bucket{route="home",le="1.0"} 2.0\n'
            'latency_seconds_bucket{route="home",le="+Inf"} 2.0\n'
            'latency_seconds_sum{route="home"} 0.55\n'
            'latency_seconds_count{route="home"} 2.0\n'
        )
        self.assertEqual(render_exposition(registry), expected)

    def test_render_summary_golden(self):
        registry = MetricRegistry(clock=lambda: 100.0)
        summary = registry.summary(
            "payload_size",
            "Payload",
            label_names=["kind"],
            quantiles=[0.5, 0.9],
        )
        child = summary.labels(kind="json")
        child.observe(2.0)
        child.observe(4.0)
        expected = (
            "# HELP payload_size Payload\n"
            "# TYPE payload_size summary\n"
            'payload_size{kind="json",quantile="0.5"} 3.0\n'
            'payload_size{kind="json",quantile="0.9"} 3.8\n'
            'payload_size_sum{kind="json"} 6.0\n'
            'payload_size_count{kind="json"} 2.0\n'
        )
        self.assertEqual(render_exposition(registry), expected)

    def test_render_info_maps_to_gauge_by_default(self):
        registry = MetricRegistry()
        registry.info("build_info", "Build", label_names=["version"]).set({"version": "1"})
        text = render_exposition(registry)
        self.assertIn("# TYPE build_info gauge", text)
        self.assertIn('build_info{version="1"} 1.0', text)

    def test_render_enum_maps_to_gauge_by_default(self):
        registry = MetricRegistry()
        registry.enum("service_state", ["starting", "running"], "State").set("running")
        text = render_exposition(registry)
        self.assertIn("# TYPE service_state gauge", text)
        self.assertIn('service_state{state="starting"} 0.0', text)
        self.assertIn('service_state{state="running"} 1.0', text)

    def test_render_openmetrics_info_type_and_eof(self):
        registry = MetricRegistry()
        registry.info("build_info", "Build", label_names=["version"]).set({"version": "1"})
        text = render_exposition(registry, openmetrics=True)
        self.assertIn("# TYPE build_info info", text)
        self.assertTrue(text.endswith("# EOF\n"))

    def test_render_openmetrics_stateset_type(self):
        registry = MetricRegistry()
        registry.enum("service_state", ["a", "b"]).set("a")
        text = render_exposition(registry, openmetrics=True)
        self.assertIn("# TYPE service_state stateset", text)

    def test_render_empty_registry(self):
        self.assertEqual(render_exposition(MetricRegistry()), "")

    def test_render_empty_openmetrics(self):
        self.assertEqual(render_exposition(MetricRegistry(), openmetrics=True), "# EOF\n")

    def test_render_escapes_label_values(self):
        registry = MetricRegistry()
        registry.gauge("escaped", label_names=["value"]).set(
            1.0, {"value": 'a"b\\c\nd'}
        )
        text = render_exposition(registry)
        self.assertIn('escaped{value="a\\"b\\\\c\\nd"} 1.0', text)

    def test_render_escapes_help_text(self):
        registry = MetricRegistry()
        registry.gauge("help_metric", "Line1\nLine2\\end").set(1.0)
        text = render_exposition(registry)
        self.assertIn("# HELP help_metric Line1\\nLine2\\\\end\n", text)

    def test_render_omits_timestamps_by_default(self):
        registry = MetricRegistry()
        registry.gauge("timestamped").set(1.0, timestamp=99.0)
        text = render_exposition(registry)
        self.assertIn("timestamped 1.0\n", text)
        self.assertNotIn("99.0", text)

    def test_render_includes_timestamps_when_requested(self):
        registry = MetricRegistry()
        registry.gauge("timestamped").set(1.0, timestamp=99.0)
        text = render_exposition(registry, include_timestamps=True)
        self.assertIn("timestamped 1.0 99.0\n", text)

    def test_render_unlabeled_metric_has_no_braces(self):
        registry = MetricRegistry()
        registry.counter("plain").inc()
        self.assertIn("plain 1.0\n", render_exposition(registry))

    def test_render_multiple_labels(self):
        registry = MetricRegistry()
        registry.gauge("multi", label_names=["zone", "host"]).set(
            2.0, {"zone": "a", "host": "b"}
        )
        self.assertIn('multi{zone="a",host="b"} 2.0', render_exposition(registry))

    def test_render_sorts_metric_families(self):
        registry = MetricRegistry()
        registry.gauge("zeta").set(1.0)
        registry.gauge("alpha").set(2.0)
        text = render_exposition(registry)
        self.assertLess(text.index("# HELP alpha"), text.index("# HELP zeta"))

    def test_render_rejects_invalid_registry(self):
        with self.assertRaises(MetricValidationError):
            render_exposition(object())

    def test_render_registry_method_delegates(self):
        registry = MetricRegistry()
        registry.counter("delegated").inc()
        self.assertEqual(registry.render_prometheus(), render_exposition(registry))

    def test_roundtrip_counter(self):
        registry = MetricRegistry()
        registry.counter("requests_total", label_names=["route"]).labels(route="x").inc(3)
        samples = parse_exposition(render_exposition(registry))
        self.assertEqual(samples, [Sample("requests_total", {"route": "x"}, 3.0)])

    def test_roundtrip_histogram(self):
        registry = MetricRegistry()
        histogram = registry.histogram("latency", buckets=[0.1, 1.0])
        histogram.observe(0.05)
        histogram.observe(0.5)
        samples = parse_exposition(render_exposition(registry))
        by_name = {}
        for sample in samples:
            by_name.setdefault(sample.name, []).append(sample)
        self.assertEqual(len(by_name["latency_bucket"]), 3)
        self.assertEqual(by_name["latency_bucket"][-1].labels["le"], "+Inf")
        self.assertEqual(by_name["latency_bucket"][-1].value, 2.0)
        self.assertEqual(by_name["latency_sum"][0].value, 0.55)
        self.assertEqual(by_name["latency_count"][0].value, 2.0)

    def test_roundtrip_summary(self):
        registry = MetricRegistry(clock=lambda: 50.0)
        registry.summary("size", quantiles=[0.5]).observe(4.0)
        samples = parse_exposition(render_exposition(registry))
        self.assertEqual(len(samples), 3)
        self.assertEqual(samples[0].labels, {"quantile": "0.5"})
        self.assertEqual(samples[0].value, 4.0)

    def test_roundtrip_escaped_labels(self):
        registry = MetricRegistry()
        value = 'a"b\\c\nd'
        registry.gauge("escaped", label_names=["value"]).set(1.0, {"value": value})
        samples = parse_exposition(render_exposition(registry))
        self.assertEqual(samples[0].labels, {"value": value})


class ExpositionParseTests(unittest.TestCase):
    def test_parse_empty_text(self):
        self.assertEqual(parse_exposition(""), [])

    def test_parse_ignores_blank_and_comments(self):
        text = "\n# HELP foo Help\n# TYPE foo counter\n   \n# a comment\nfoo 1\n# EOF\n"
        self.assertEqual(parse_exposition(text), [Sample("foo", {}, 1.0)])

    def test_parse_numeric_formats(self):
        samples = parse_exposition("a 1\nb -2.5\nc 1e3\nd .25\ne 5.\n")
        self.assertEqual([sample.value for sample in samples], [1.0, -2.5, 1000.0, 0.25, 5.0])

    def test_parse_special_values(self):
        samples = parse_exposition("a NaN\nb +Inf\nc -Inf\n")
        self.assertTrue(math.isnan(samples[0].value))
        self.assertEqual(samples[1].value, math.inf)
        self.assertEqual(samples[2].value, -math.inf)

    def test_parse_labels_and_values(self):
        samples = parse_exposition('foo{route="home",method="GET"} 3.5\n')
        self.assertEqual(
            samples,
            [Sample("foo", {"route": "home", "method": "GET"}, 3.5)],
        )

    def test_parse_escaped_labels(self):
        text = 'escaped{path="a\\\\b",quote="say \\"hi\\"",multiline="line1\\nline2"} 1\n'
        sample = parse_exposition(text)[0]
        self.assertEqual(sample.labels["path"], "a\\b")
        self.assertEqual(sample.labels["quote"], 'say "hi"')
        self.assertEqual(sample.labels["multiline"], "line1\nline2")

    def test_parse_empty_label_block(self):
        self.assertEqual(parse_exposition("foo{} 1\n"), [Sample("foo", {}, 1.0)])

    def test_parse_whitespace_inside_label_block(self):
        sample = parse_exposition('foo { a = "b" , c = "d" } 1\n')[0]
        self.assertEqual(sample.labels, {"a": "b", "c": "d"})

    def test_parse_ignores_timestamp(self):
        sample = parse_exposition("foo 1 1700000000000\n")[0]
        self.assertEqual(sample, Sample("foo", {}, 1.0))

    def test_parse_ignores_trailing_comment(self):
        samples = parse_exposition("foo 1 # comment\nbar 2 12 # exemplar\n")
        self.assertEqual([sample.name for sample in samples], ["foo", "bar"])

    def test_parse_multiple_samples_in_order(self):
        samples = parse_exposition("b 2\na 1\nb 3\n")
        self.assertEqual([(s.name, s.value) for s in samples], [("b", 2.0), ("a", 1.0), ("b", 3.0)])

    def test_parse_metric_name_with_colon(self):
        self.assertEqual(parse_exposition("http:requests_total 2\n")[0].name, "http:requests_total")

    def test_parse_tolerates_trailing_comma(self):
        sample = parse_exposition('foo{a="b",} 1\n')[0]
        self.assertEqual(sample.labels, {"a": "b"})

    def test_sample_fields(self):
        sample = Sample("foo", {"a": "b"}, 2.0)
        self.assertEqual(sample.name, "foo")
        self.assertEqual(sample.labels, {"a": "b"})
        self.assertEqual(sample.value, 2.0)

    def test_parse_non_string_raises_type_error(self):
        with self.assertRaises(TypeError):
            parse_exposition(b"foo 1\n")  # type: ignore[arg-type]

    def test_parse_invalid_value_reports_line(self):
        with self.assertRaises(ExpositionParseError) as context:
            parse_exposition("foo 1\nbar nope\n")
        self.assertEqual(context.exception.line_number, 2)
        self.assertIn("Line 2", str(context.exception))

    def test_parse_missing_value_reports_line(self):
        with self.assertRaises(ExpositionParseError) as context:
            parse_exposition("foo\n")
        self.assertEqual(context.exception.line_number, 1)

    def test_parse_invalid_metric_name_reports_line(self):
        with self.assertRaises(ExpositionParseError) as context:
            parse_exposition("1foo 1\n")
        self.assertEqual(context.exception.line_number, 1)

    def test_parse_unterminated_label_value_reports_line(self):
        with self.assertRaises(ExpositionParseError) as context:
            parse_exposition('foo{a="b} 1\n')
        self.assertEqual(context.exception.line_number, 1)

    def test_parse_duplicate_label_reports_line(self):
        with self.assertRaises(ExpositionParseError) as context:
            parse_exposition('foo{a="1",a="2"} 1\n')
        self.assertEqual(context.exception.line_number, 1)

    def test_parse_unknown_escape_reports_line(self):
        with self.assertRaises(ExpositionParseError) as context:
            parse_exposition('foo{a="\\q"} 1\n')
        self.assertEqual(context.exception.line_number, 1)

    def test_parse_invalid_timestamp_reports_line(self):
        with self.assertRaises(ExpositionParseError) as context:
            parse_exposition("foo 1 not-a-time\n")
        self.assertEqual(context.exception.line_number, 1)

    def test_parse_trailing_content_reports_line(self):
        with self.assertRaises(ExpositionParseError) as context:
            parse_exposition("foo 1 2 extra\n")
        self.assertEqual(context.exception.line_number, 1)

    def test_parse_line_number_counts_blank_and_comment_lines(self):
        with self.assertRaises(ExpositionParseError) as context:
            parse_exposition("\n# comment\n\nfoo bad\n")
        self.assertEqual(context.exception.line_number, 4)

    def test_parse_unterminated_label_block_reports_line(self):
        with self.assertRaises(ExpositionParseError) as context:
            parse_exposition('foo{a="b" 1\n')
        self.assertEqual(context.exception.line_number, 1)


if __name__ == "__main__":
    unittest.main()
