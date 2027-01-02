"""Unit tests for tracing identifiers, traceparent, tracestate, and baggage."""

from __future__ import annotations

import unittest

from flowforge.tracing import (
    Baggage,
    InvalidBaggageError,
    InvalidSpanIdError,
    InvalidTraceIdError,
    InvalidTraceParentError,
    InvalidTraceStateError,
    SpanContext,
    SpanId,
    SpanKind,
    SpanSnapshot,
    SpanStatus,
    TraceId,
    TraceParent,
    TraceState,
    format_traceparent,
    parse_traceparent,
)

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN_ID = "00f067aa0ba902b7"
PARENT = f"00-{TRACE_ID}-{SPAN_ID}-01"


class TraceIdTests(unittest.TestCase):
    def test_valid_trace_id_preserves_value(self) -> None:
        trace_id = TraceId(TRACE_ID)
        self.assertEqual(str(trace_id), TRACE_ID)
        self.assertEqual(len(trace_id), 32)

    def test_generated_trace_id_is_valid_and_nonzero(self) -> None:
        trace_id = TraceId.generate()
        self.assertIsInstance(trace_id, TraceId)
        self.assertEqual(len(trace_id), 32)
        self.assertNotEqual(trace_id, "0" * 32)

    def test_trace_id_rejects_all_zero(self) -> None:
        with self.assertRaises(InvalidTraceIdError):
            TraceId("0" * 32)

    def test_trace_id_rejects_uppercase(self) -> None:
        with self.assertRaises(InvalidTraceIdError):
            TraceId(TRACE_ID.upper())

    def test_trace_id_rejects_short_value(self) -> None:
        with self.assertRaises(InvalidTraceIdError):
            TraceId("abc")

    def test_trace_id_rejects_long_value(self) -> None:
        with self.assertRaises(InvalidTraceIdError):
            TraceId("a" * 33)

    def test_trace_id_rejects_non_string(self) -> None:
        with self.assertRaises(InvalidTraceIdError):
            TraceId(123)  # type: ignore[arg-type]

    def test_trace_id_rejects_non_hex(self) -> None:
        with self.assertRaises(InvalidTraceIdError):
            TraceId("g" * 32)


class SpanIdTests(unittest.TestCase):
    def test_valid_span_id_preserves_value(self) -> None:
        span_id = SpanId(SPAN_ID)
        self.assertEqual(str(span_id), SPAN_ID)

    def test_generated_span_id_is_valid_and_nonzero(self) -> None:
        span_id = SpanId.generate()
        self.assertIsInstance(span_id, SpanId)
        self.assertEqual(len(span_id), 16)
        self.assertNotEqual(span_id, "0" * 16)

    def test_span_id_rejects_all_zero(self) -> None:
        with self.assertRaises(InvalidSpanIdError):
            SpanId("0" * 16)

    def test_span_id_rejects_uppercase(self) -> None:
        with self.assertRaises(InvalidSpanIdError):
            SpanId(SPAN_ID.upper())

    def test_span_id_rejects_short_value(self) -> None:
        with self.assertRaises(InvalidSpanIdError):
            SpanId("abc")

    def test_span_id_rejects_non_string(self) -> None:
        with self.assertRaises(InvalidSpanIdError):
            SpanId(None)  # type: ignore[arg-type]


class TraceParentTests(unittest.TestCase):
    def test_parse_sampled_traceparent(self) -> None:
        parent = parse_traceparent(PARENT)
        self.assertEqual(parent.trace_id, TRACE_ID)
        self.assertEqual(parent.span_id, SPAN_ID)
        self.assertTrue(parent.sampled)
        self.assertEqual(parent.version, "00")

    def test_parse_unsampled_traceparent(self) -> None:
        parent = parse_traceparent(f"00-{TRACE_ID}-{SPAN_ID}-00")
        self.assertFalse(parent.sampled)

    def test_parse_traceparent_roundtrip(self) -> None:
        self.assertEqual(parse_traceparent(PARENT).to_header(), PARENT)

    def test_format_traceparent_roundtrip(self) -> None:
        value = format_traceparent(TRACE_ID, SPAN_ID, sampled=False)
        parsed = parse_traceparent(value)
        self.assertFalse(parsed.sampled)
        self.assertEqual(parsed.to_header(), value)

    def test_parse_traceparent_accepts_future_version(self) -> None:
        parent = parse_traceparent(f"01-{TRACE_ID}-{SPAN_ID}-01-abcdef")
        self.assertEqual(parent.version, "01")

    def test_parse_traceparent_rejects_empty(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent("")

    def test_parse_traceparent_rejects_non_string(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(123)  # type: ignore[arg-type]

    def test_parse_traceparent_rejects_surrounding_space(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(f" {PARENT}")

    def test_parse_traceparent_rejects_too_few_parts(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(f"00-{TRACE_ID}-{SPAN_ID}")

    def test_parse_traceparent_rejects_v00_extra_parts(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(f"{PARENT}-extra")

    def test_parse_traceparent_rejects_version_ff(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(f"ff-{TRACE_ID}-{SPAN_ID}-00")

    def test_parse_traceparent_rejects_malformed_version(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(f"0-{TRACE_ID}-{SPAN_ID}-00")

    def test_parse_traceparent_rejects_malformed_future_extra(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(f"01-{TRACE_ID}-{SPAN_ID}-00-xyz")

    def test_parse_traceparent_rejects_zero_trace_id(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(f"00-{'0' * 32}-{SPAN_ID}-00")

    def test_parse_traceparent_rejects_zero_parent_id(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(f"00-{TRACE_ID}-{'0' * 16}-00")

    def test_parse_traceparent_rejects_uppercase_trace_id(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(f"00-{TRACE_ID.upper()}-{SPAN_ID}-00")

    def test_parse_traceparent_rejects_malformed_flags(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            parse_traceparent(f"00-{TRACE_ID}-{SPAN_ID}-1")

    def test_parse_traceparent_ignores_non_sampling_flag_bits(self) -> None:
        parent = parse_traceparent(f"00-{TRACE_ID}-{SPAN_ID}-02")
        self.assertFalse(parent.sampled)

    def test_traceparent_sampled_flag_is_strict_bool(self) -> None:
        with self.assertRaises(InvalidTraceParentError):
            TraceParent(TraceId(TRACE_ID), SpanId(SPAN_ID), sampled=1)  # type: ignore[arg-type]


class TraceStateTests(unittest.TestCase):
    def test_empty_tracestate(self) -> None:
        state = TraceState()
        self.assertEqual(state.to_header(), "")
        self.assertEqual(len(state), 0)

    def test_parse_simple_tracestate(self) -> None:
        state = TraceState.from_header("rojo=00f067aa0ba902b7,congo=t61rcWkgMzE")
        self.assertEqual(state["rojo"], "00f067aa0ba902b7")
        self.assertEqual(state.to_header(), "rojo=00f067aa0ba902b7,congo=t61rcWkgMzE")

    def test_parse_tenant_tracestate_key(self) -> None:
        state = TraceState.from_header("tenant@vendor=value")
        self.assertEqual(state["tenant@vendor"], "value")

    def test_tracestate_from_empty_header(self) -> None:
        self.assertEqual(len(TraceState.from_header("  ")), 0)

    def test_tracestate_rejects_empty_member(self) -> None:
        with self.assertRaises(InvalidTraceStateError):
            TraceState.from_header("rojo=value,,congo=value")

    def test_tracestate_rejects_missing_equals(self) -> None:
        with self.assertRaises(InvalidTraceStateError):
            TraceState.from_header("rojo")

    def test_tracestate_rejects_value_with_equals(self) -> None:
        with self.assertRaises(InvalidTraceStateError):
            TraceState.from_header("rojo=a=b")

    def test_tracestate_rejects_uppercase_key(self) -> None:
        with self.assertRaises(InvalidTraceStateError):
            TraceState.from_header("Rojo=value")

    def test_tracestate_rejects_duplicate_key(self) -> None:
        with self.assertRaises(InvalidTraceStateError):
            TraceState.from_header("rojo=a,rojo=b")

    def test_tracestate_rejects_leading_space_value(self) -> None:
        with self.assertRaises(InvalidTraceStateError):
            TraceState.from_header("rojo= value")

    def test_tracestate_rejects_trailing_space_value(self) -> None:
        with self.assertRaises(InvalidTraceStateError):
            TraceState.from_header("rojo=value ")

    def test_tracestate_rejects_more_than_32_members(self) -> None:
        header = ",".join(f"k{i}=v" for i in range(33))
        with self.assertRaises(InvalidTraceStateError):
            TraceState.from_header(header)

    def test_tracestate_get_default(self) -> None:
        self.assertEqual(TraceState().get("missing", "fallback"), "fallback")

    def test_tracestate_missing_key_raises(self) -> None:
        with self.assertRaises(KeyError):
            TraceState()["missing"]

    def test_tracestate_membership_and_dict(self) -> None:
        state = TraceState((("rojo", "a"),))
        self.assertIn("rojo", state)
        self.assertEqual(state.as_dict(), {"rojo": "a"})


class SpanContextTests(unittest.TestCase):
    def test_span_context_traceparent_roundtrip(self) -> None:
        context = SpanContext.from_traceparent(PARENT)
        self.assertEqual(context.trace_id, TRACE_ID)
        self.assertEqual(context.span_id, SPAN_ID)
        self.assertEqual(context.to_traceparent(), PARENT)

    def test_span_context_from_traceparent_with_tracestate(self) -> None:
        context = SpanContext.from_traceparent(PARENT, tracestate="rojo=value")
        self.assertEqual(context.tracestate["rojo"], "value")

    def test_span_context_preserves_tracestate_header(self) -> None:
        state = TraceState.from_header("rojo=value,congo=test")
        context = SpanContext.from_traceparent(PARENT, tracestate=state)
        self.assertEqual(context.tracestate.to_header(), "rojo=value,congo=test")

    def test_span_context_rejects_invalid_sampled_type(self) -> None:
        with self.assertRaises(Exception):
            SpanContext(TraceId(TRACE_ID), SpanId(SPAN_ID), sampled="yes")  # type: ignore[arg-type]

    def test_span_context_accepts_mapping_tracestate(self) -> None:
        context = SpanContext(TraceId(TRACE_ID), SpanId(SPAN_ID), tracestate={"rojo": "a"})
        self.assertEqual(context.tracestate["rojo"], "a")

    def test_trace_id_generation_produces_distinct_values(self) -> None:
        values = {TraceId.generate() for _ in range(50)}
        self.assertEqual(len(values), 50)

    def test_span_id_generation_produces_distinct_values(self) -> None:
        values = {SpanId.generate() for _ in range(50)}
        self.assertEqual(len(values), 50)

    def test_parse_standard_w3c_example(self) -> None:
        parent = parse_traceparent("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")
        self.assertEqual(parent.trace_id, "4bf92f3577b34da6a3ce929d0e0e4736")
        self.assertEqual(parent.span_id, "00f067aa0ba902b7")


class BaggageTests(unittest.TestCase):
    def test_empty_baggage(self) -> None:
        baggage = Baggage()
        self.assertEqual(len(baggage), 0)
        self.assertEqual(baggage.to_header(), "")

    def test_baggage_header_roundtrip(self) -> None:
        baggage = Baggage((("userId", "alice"), ("region", "eu-west")))
        self.assertEqual(Baggage.from_header(baggage.to_header()), baggage)

    def test_baggage_percent_encoding_roundtrip(self) -> None:
        baggage = Baggage((("userId", "alice@example.com"), ("note", "a b,c=d")))
        header = baggage.to_header()
        self.assertIn("%40", header)
        self.assertIn("%20", header)
        self.assertIn("%2C", header)
        self.assertEqual(Baggage.from_header(header), baggage)

    def test_baggage_utf8_roundtrip(self) -> None:
        baggage = Baggage((("city", "北京"),))
        self.assertEqual(Baggage.from_header(baggage.to_header()), baggage)

    def test_baggage_from_mapping(self) -> None:
        baggage = Baggage.from_mapping({"tenant": "acme", "tier": "gold"})
        self.assertEqual(baggage.as_dict(), {"tenant": "acme", "tier": "gold"})

    def test_baggage_from_header_ignores_properties(self) -> None:
        baggage = Baggage.from_header("userId=alice;prop=1, region=eu;another=yes")
        self.assertEqual(baggage.as_dict(), {"userId": "alice", "region": "eu"})

    def test_baggage_rejects_invalid_key(self) -> None:
        with self.assertRaises(InvalidBaggageError):
            Baggage((("bad key", "value"),))

    def test_baggage_rejects_empty_key(self) -> None:
        with self.assertRaises(InvalidBaggageError):
            Baggage((("", "value"),))

    def test_baggage_rejects_control_char_in_value(self) -> None:
        with self.assertRaises(InvalidBaggageError):
            Baggage((("key", "bad\nvalue"),))

    def test_baggage_rejects_non_string_value(self) -> None:
        with self.assertRaises(InvalidBaggageError):
            Baggage((("key", 123),))  # type: ignore[arg-type]

    def test_baggage_rejects_duplicate_key(self) -> None:
        with self.assertRaises(InvalidBaggageError):
            Baggage((("key", "a"), ("key", "b")))

    def test_baggage_rejects_empty_header_member(self) -> None:
        with self.assertRaises(InvalidBaggageError):
            Baggage.from_header("a=b,,c=d")

    def test_baggage_rejects_missing_equals(self) -> None:
        with self.assertRaises(InvalidBaggageError):
            Baggage.from_header("a")

    def test_baggage_rejects_invalid_percent_encoding(self) -> None:
        with self.assertRaises(InvalidBaggageError):
            Baggage.from_header("key=bad%ZZ")

    def test_baggage_rejects_invalid_property(self) -> None:
        with self.assertRaises(InvalidBaggageError):
            Baggage.from_header("key=value;broken")

    def test_baggage_set_replaces_in_place(self) -> None:
        baggage = Baggage((("a", "1"), ("b", "2")))
        updated = baggage.set("a", "3")
        self.assertEqual(updated.entries, (("a", "3"), ("b", "2")))

    def test_baggage_set_appends_new_key(self) -> None:
        baggage = Baggage((("a", "1"),)).set("b", "2")
        self.assertEqual(baggage.entries, (("a", "1"), ("b", "2")))

    def test_baggage_delete_removes_key(self) -> None:
        baggage = Baggage((("a", "1"), ("b", "2"))).delete("a")
        self.assertEqual(baggage.entries, (("b", "2"),))

    def test_baggage_merge_overwrites(self) -> None:
        baggage = Baggage((("a", "1"),)).merge(Baggage((("a", "2"), ("b", "3"))))
        self.assertEqual(baggage.as_dict(), {"a": "2", "b": "3"})

    def test_baggage_merge_keeps_existing_when_overwrite_false(self) -> None:
        baggage = Baggage((("a", "1"),)).merge(
            Baggage((("a", "2"), ("b", "3"))), overwrite=False
        )
        self.assertEqual(baggage.as_dict(), {"a": "1", "b": "3"})

    def test_baggage_get_and_missing_key(self) -> None:
        baggage = Baggage((("a", "1"),))
        self.assertEqual(baggage.get("a"), "1")
        self.assertIsNone(baggage.get("missing"))
        with self.assertRaises(KeyError):
            baggage["missing"]


class SpanModelTests(unittest.TestCase):
    def test_span_kind_values(self) -> None:
        self.assertEqual(
            {kind.value for kind in SpanKind},
            {"internal", "server", "client", "producer", "consumer"},
        )

    def test_span_status_values(self) -> None:
        self.assertEqual(
            {status.value for status in SpanStatus},
            {"unset", "ok", "error"},
        )

    def test_span_snapshot_requires_name(self) -> None:
        with self.assertRaises(Exception):
            SpanSnapshot(
                trace_id=TraceId(TRACE_ID),
                span_id=SpanId(SPAN_ID),
                parent_id=None,
                name="",
                kind=SpanKind.INTERNAL,
                start_time=__import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc
                ),
            )


if __name__ == "__main__":
    unittest.main()
