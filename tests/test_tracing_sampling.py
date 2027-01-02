"""Unit tests for deterministic trace samplers and parent-based sampling."""

from __future__ import annotations

import unittest
from collections.abc import Mapping
from typing import Any

from flowforge.tracing import (
    AlwaysOff,
    AlwaysOffSampler,
    AlwaysOn,
    AlwaysOnSampler,
    InvalidTraceIdError,
    InMemorySpanExporter,
    ParentBased,
    ParentBasedSampler,
    SamplingError,
    Sampler,
    SpanContext,
    SpanId,
    TraceId,
    TraceIdRatio,
    TraceIdRatioSampler,
    Tracer,
)

LOW_TRACE = TraceId("00000000000000000000000000000001")
BOUNDARY_HALF = TraceId("8" + "0" * 31)
BELOW_HALF = TraceId("7" + "f" * 31)
ABOVE_HALF = TraceId("8" + "0" * 30 + "1")
MAX_TRACE = TraceId("f" * 32)


class RecordingSampler(Sampler):
    def __init__(self, decision: bool = True) -> None:
        self.decision = decision
        self.calls: list[dict[str, Any]] = []

    def should_sample(
        self,
        trace_id: TraceId,
        *,
        parent_sampled: bool | None = None,
        name: str | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> bool:
        self.calls.append(
            {
                "trace_id": trace_id,
                "parent_sampled": parent_sampled,
                "name": name,
                "attributes": attributes,
            }
        )
        return self.decision


class AlwaysOnOffTests(unittest.TestCase):
    def test_always_on_samples(self) -> None:
        self.assertTrue(AlwaysOnSampler().should_sample(LOW_TRACE))

    def test_always_on_ignores_parent_decision(self) -> None:
        self.assertTrue(
            AlwaysOnSampler().should_sample(
                LOW_TRACE,
                parent_sampled=False,
                name="operation",
                attributes={"key": "value"},
            )
        )

    def test_always_on_repr(self) -> None:
        self.assertEqual(repr(AlwaysOnSampler()), "AlwaysOnSampler()")

    def test_always_off_drops(self) -> None:
        self.assertFalse(AlwaysOffSampler().should_sample(LOW_TRACE))

    def test_always_off_ignores_parent_decision(self) -> None:
        self.assertFalse(
            AlwaysOffSampler().should_sample(
                LOW_TRACE,
                parent_sampled=True,
                name="operation",
                attributes={"key": "value"},
            )
        )

    def test_always_off_repr(self) -> None:
        self.assertEqual(repr(AlwaysOffSampler()), "AlwaysOffSampler()")

    def test_sampler_aliases(self) -> None:
        self.assertIs(AlwaysOn, AlwaysOnSampler)
        self.assertIs(AlwaysOff, AlwaysOffSampler)
        self.assertIs(ParentBased, ParentBasedSampler)
        self.assertIs(TraceIdRatio, TraceIdRatioSampler)

    def test_sampler_interface_is_abstract(self) -> None:
        with self.assertRaises(TypeError):
            Sampler()  # type: ignore[abstract]


class TraceIdRatioSamplerTests(unittest.TestCase):
    def test_zero_ratio_never_samples(self) -> None:
        sampler = TraceIdRatioSampler(0.0)
        self.assertFalse(sampler.should_sample(LOW_TRACE))
        self.assertFalse(sampler.should_sample(MAX_TRACE))

    def test_one_ratio_always_samples(self) -> None:
        sampler = TraceIdRatioSampler(1.0)
        self.assertTrue(sampler.should_sample(LOW_TRACE))
        self.assertTrue(sampler.should_sample(MAX_TRACE))

    def test_integer_zero_and_one_ratios(self) -> None:
        self.assertFalse(TraceIdRatioSampler(0).should_sample(LOW_TRACE))
        self.assertTrue(TraceIdRatioSampler(1).should_sample(MAX_TRACE))

    def test_half_ratio_threshold(self) -> None:
        sampler = TraceIdRatioSampler(0.5)
        self.assertEqual(sampler.threshold, 1 << 127)
        self.assertEqual(sampler.ratio, 0.5)

    def test_quarter_ratio_threshold(self) -> None:
        self.assertEqual(TraceIdRatioSampler(0.25).threshold, 1 << 126)

    def test_tenth_ratio_threshold(self) -> None:
        sampler = TraceIdRatioSampler(0.1)
        self.assertEqual(sampler.threshold, int(0.1 * (1 << 128)))

    def test_below_threshold_is_sampled(self) -> None:
        self.assertTrue(TraceIdRatioSampler(0.5).should_sample(BELOW_HALF))

    def test_exact_threshold_is_not_sampled(self) -> None:
        self.assertFalse(TraceIdRatioSampler(0.5).should_sample(BOUNDARY_HALF))

    def test_above_threshold_is_not_sampled(self) -> None:
        self.assertFalse(TraceIdRatioSampler(0.5).should_sample(ABOVE_HALF))

    def test_same_trace_id_is_deterministic(self) -> None:
        sampler = TraceIdRatioSampler(0.37)
        decisions = {sampler.should_sample(ABOVE_HALF) for _ in range(50)}
        self.assertEqual(len(decisions), 1)

    def test_fresh_sampler_makes_same_decision(self) -> None:
        first = TraceIdRatioSampler(0.37).should_sample(ABOVE_HALF)
        second = TraceIdRatioSampler(0.37).should_sample(ABOVE_HALF)
        self.assertEqual(first, second)

    def test_decision_order_does_not_matter(self) -> None:
        sampler = TraceIdRatioSampler(0.5)
        first = sampler.should_sample(BELOW_HALF)
        sampler.should_sample(ABOVE_HALF)
        self.assertEqual(first, sampler.should_sample(BELOW_HALF))

    def test_string_trace_id_is_coerced(self) -> None:
        self.assertTrue(TraceIdRatioSampler(1.0).should_sample(str(LOW_TRACE)))  # type: ignore[arg-type]

    def test_invalid_trace_id_is_rejected(self) -> None:
        with self.assertRaises(InvalidTraceIdError):
            TraceIdRatioSampler(0.5).should_sample(TraceId("0" * 32))

    def test_uppercase_trace_id_is_rejected(self) -> None:
        with self.assertRaises(InvalidTraceIdError):
            TraceIdRatioSampler(0.5).should_sample("A" * 32)  # type: ignore[arg-type]

    def test_negative_ratio_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            TraceIdRatioSampler(-0.1)

    def test_ratio_above_one_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            TraceIdRatioSampler(1.1)

    def test_nan_ratio_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            TraceIdRatioSampler(float("nan"))

    def test_positive_infinity_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            TraceIdRatioSampler(float("inf"))

    def test_negative_infinity_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            TraceIdRatioSampler(float("-inf"))

    def test_boolean_ratio_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            TraceIdRatioSampler(True)  # type: ignore[arg-type]

    def test_string_ratio_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            TraceIdRatioSampler("0.5")  # type: ignore[arg-type]

    def test_none_ratio_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            TraceIdRatioSampler(None)  # type: ignore[arg-type]

    def test_repr_includes_ratio(self) -> None:
        self.assertEqual(repr(TraceIdRatioSampler(0.25)), "TraceIdRatioSampler(ratio=0.25)")

    def test_parent_sampled_flag_does_not_override_ratio(self) -> None:
        sampler = TraceIdRatioSampler(0.0)
        self.assertFalse(sampler.should_sample(MAX_TRACE, parent_sampled=True))


class ParentBasedSamplerTests(unittest.TestCase):
    def test_default_root_is_always_on(self) -> None:
        sampler = ParentBasedSampler()
        self.assertIsInstance(sampler.root, AlwaysOnSampler)
        self.assertTrue(sampler.should_sample(LOW_TRACE))

    def test_root_delegation_uses_always_off(self) -> None:
        sampler = ParentBasedSampler(AlwaysOffSampler())
        self.assertFalse(sampler.should_sample(LOW_TRACE))

    def test_sampled_parent_is_honored_by_default(self) -> None:
        sampler = ParentBasedSampler(AlwaysOffSampler())
        self.assertTrue(sampler.should_sample(LOW_TRACE, parent_sampled=True))

    def test_unsampled_parent_is_honored_by_default(self) -> None:
        sampler = ParentBasedSampler(AlwaysOnSampler())
        self.assertFalse(sampler.should_sample(LOW_TRACE, parent_sampled=False))

    def test_sampled_parent_override_can_reject_children(self) -> None:
        sampler = ParentBasedSampler(sampled_parent=False)
        self.assertFalse(sampler.should_sample(LOW_TRACE, parent_sampled=True))

    def test_sampled_parent_override_can_sample_children(self) -> None:
        sampler = ParentBasedSampler(sampled_parent=True)
        self.assertTrue(sampler.should_sample(LOW_TRACE, parent_sampled=True))

    def test_unsampled_parent_override_can_sample_children(self) -> None:
        sampler = ParentBasedSampler(unsampled_parent=True)
        self.assertTrue(sampler.should_sample(LOW_TRACE, parent_sampled=False))

    def test_unsampled_parent_override_can_reject_children(self) -> None:
        sampler = ParentBasedSampler(unsampled_parent=False)
        self.assertFalse(sampler.should_sample(LOW_TRACE, parent_sampled=False))

    def test_root_receives_sampling_metadata(self) -> None:
        root = RecordingSampler(True)
        sampler = ParentBasedSampler(root)
        attributes = {"http.method": "GET"}
        self.assertTrue(
            sampler.should_sample(
                LOW_TRACE,
                parent_sampled=None,
                name="request",
                attributes=attributes,
            )
        )
        self.assertEqual(len(root.calls), 1)
        self.assertEqual(root.calls[0]["trace_id"], LOW_TRACE)
        self.assertIsNone(root.calls[0]["parent_sampled"])
        self.assertEqual(root.calls[0]["name"], "request")
        self.assertIs(root.calls[0]["attributes"], attributes)

    def test_sampled_parent_does_not_call_root(self) -> None:
        root = RecordingSampler(False)
        self.assertTrue(ParentBasedSampler(root).should_sample(LOW_TRACE, parent_sampled=True))
        self.assertEqual(root.calls, [])

    def test_unsampled_parent_does_not_call_root(self) -> None:
        root = RecordingSampler(True)
        self.assertFalse(ParentBasedSampler(root).should_sample(LOW_TRACE, parent_sampled=False))
        self.assertEqual(root.calls, [])

    def test_root_false_decision_used_for_remote_unknown_parent(self) -> None:
        root = RecordingSampler(False)
        self.assertFalse(ParentBasedSampler(root).should_sample(LOW_TRACE, parent_sampled=None))

    def test_invalid_trace_id_rejected_even_with_parent(self) -> None:
        with self.assertRaises(InvalidTraceIdError):
            ParentBasedSampler().should_sample("not-a-trace-id", parent_sampled=True)  # type: ignore[arg-type]

    def test_invalid_root_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            ParentBasedSampler(root=object())  # type: ignore[arg-type]

    def test_invalid_sampled_parent_override_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            ParentBasedSampler(sampled_parent="yes")  # type: ignore[arg-type]

    def test_invalid_unsampled_parent_override_rejected(self) -> None:
        with self.assertRaises(SamplingError):
            ParentBasedSampler(unsampled_parent=1)  # type: ignore[arg-type]

    def test_repr_includes_root(self) -> None:
        self.assertEqual(
            repr(ParentBasedSampler(AlwaysOffSampler())),
            "ParentBasedSampler(root=AlwaysOffSampler())",
        )


class SamplerTracerIntegrationTests(unittest.TestCase):
    def test_always_on_span_is_exported(self) -> None:
        exporter = InMemorySpanExporter()
        tracer = Tracer(sampler=AlwaysOnSampler(), exporter=exporter)
        span = tracer.start_span("sampled")
        self.assertTrue(span.sampled)
        self.assertTrue(span.is_recording)
        span.end()
        self.assertEqual(len(exporter.get_finished_spans()), 1)

    def test_always_off_span_is_not_exported(self) -> None:
        exporter = InMemorySpanExporter()
        tracer = Tracer(sampler=AlwaysOffSampler(), exporter=exporter)
        span = tracer.start_span("unsampled")
        self.assertFalse(span.sampled)
        self.assertFalse(span.is_recording)
        self.assertFalse(span.set_attribute("key", "value"))
        span.end()
        self.assertEqual(exporter.get_finished_spans(), ())

    def test_parent_based_honors_unsampled_remote_parent(self) -> None:
        exporter = InMemorySpanExporter()
        tracer = Tracer(sampler=ParentBasedSampler(AlwaysOnSampler()), exporter=exporter)
        parent = SpanContext(TraceId("a" * 32), SpanId("b" * 16), sampled=False)
        span = tracer.start_span("child", parent=parent)
        self.assertFalse(span.sampled)
        span.end()
        self.assertEqual(exporter.get_finished_spans(), ())

    def test_parent_based_honors_sampled_remote_parent(self) -> None:
        exporter = InMemorySpanExporter()
        tracer = Tracer(sampler=ParentBasedSampler(AlwaysOffSampler()), exporter=exporter)
        parent = SpanContext(TraceId("a" * 32), SpanId("b" * 16), sampled=True)
        span = tracer.start_span("child", parent=parent)
        self.assertTrue(span.sampled)
        self.assertEqual(span.trace_id, "a" * 32)
        self.assertEqual(span.parent_id, "b" * 16)
        span.end()
        self.assertEqual(len(exporter.get_finished_spans()), 1)

    def test_tracer_passes_name_and_attributes_to_sampler(self) -> None:
        sampler = RecordingSampler(True)
        tracer = Tracer(sampler=sampler)
        tracer.start_span("operation", attributes={"service": "billing"})
        self.assertEqual(len(sampler.calls), 1)
        self.assertEqual(sampler.calls[0]["name"], "operation")
        self.assertEqual(sampler.calls[0]["attributes"]["service"], "billing")
        self.assertIsNone(sampler.calls[0]["parent_sampled"])

    def test_ratio_sampler_integration_is_deterministic(self) -> None:
        parent = SpanContext(BOUNDARY_HALF, SpanId("1" * 16), sampled=True)
        tracer = Tracer(sampler=TraceIdRatioSampler(0.5))
        first = tracer.start_span("first", parent=parent)
        second = tracer.start_span("second", parent=parent)
        self.assertFalse(first.sampled)
        self.assertFalse(second.sampled)


if __name__ == "__main__":
    unittest.main()
