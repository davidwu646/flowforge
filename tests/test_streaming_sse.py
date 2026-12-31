"""Tests for Server-Sent Events encoding, decoding, and resume parsing."""

from __future__ import annotations

import json
import unittest

from flowforge.streaming import (
    DEFAULT_HEARTBEAT_COMMENT,
    HEARTBEAT,
    RunEvent,
    SSEDecodeError,
    SSEDecoder,
    SSEEvent,
    decode_events,
    encode_comment,
    encode_event,
    encode_run_event,
    heartbeat_comment,
    parse_last_event_id,
    parse_last_event_seq,
)
from flowforge.streaming.events import EventValidationError


def sample_event(seq: int = 7) -> RunEvent:
    return RunEvent(
        run_id="run-1",
        seq=seq,
        type="node_finished",
        ts=12.25,
        node_id="node-a",
        payload={"output": {"a": 1}, "note": "line1\nline2"},
    )


class SSEEncodingTests(unittest.TestCase):
    def test_encode_event_with_all_fields(self) -> None:
        raw = encode_event("hello", event="greeting", id=42, retry=1500)
        self.assertEqual(
            raw,
            b"id: 42\nevent: greeting\nretry: 1500\ndata: hello\n\n",
        )

    def test_encode_event_without_fields_encodes_empty_data(self) -> None:
        self.assertEqual(encode_event(), b"data:\n\n")

    def test_encode_event_string_data_is_not_double_encoded(self) -> None:
        self.assertEqual(encode_event("plain text"), b"data: plain text\n\n")

    def test_encode_event_mapping_is_json_encoded(self) -> None:
        raw = encode_event({"b": [1, 2], "a": True})
        event = decode_events(raw)[0]
        self.assertEqual(event.data, '{"b":[1,2],"a":true}')
        self.assertEqual(json.loads(event.data), {"b": [1, 2], "a": True})

    def test_encode_event_list_and_number_are_json_encoded(self) -> None:
        self.assertEqual(encode_event([1, 2])[:8], b"data: [1")
        self.assertEqual(decode_events(encode_event(123))[0].data, "123")
        self.assertEqual(decode_events(encode_event(False))[0].data, "false")
        self.assertEqual(decode_events(encode_event(None))[0].data, "")

    def test_encode_event_multiline_data_splits_lines(self) -> None:
        raw = encode_event("first\nsecond\nthird")
        self.assertEqual(raw, b"data: first\ndata: second\ndata: third\n\n")
        decoded = decode_events(raw)[0]
        self.assertEqual(decoded.data, "first\nsecond\nthird")

    def test_encode_event_normalizes_crlf_and_cr_in_string_data(self) -> None:
        raw = encode_event("a\r\nb\rc")
        self.assertEqual(raw, b"data: a\ndata: b\ndata: c\n\n")
        self.assertEqual(decode_events(raw)[0].data, "a\nb\nc")

    def test_encode_event_preserves_empty_and_single_space_lines(self) -> None:
        raw = encode_event("a\n\n b\n \n")
        self.assertEqual(raw, b"data: a\ndata:\ndata:  b\ndata:  \ndata:\n\n")
        self.assertEqual(decode_events(raw)[0].data, "a\n\n b\n \n")

    def test_encode_event_accepts_bytes_data(self) -> None:
        self.assertEqual(encode_event(b"utf8-\xc3\xa9"), "data: utf8-é\n\n".encode("utf-8"))
        with self.assertRaises(EventValidationError):
            encode_event(b"\xff")

    def test_encode_event_rejects_unsupported_data(self) -> None:
        with self.assertRaises(EventValidationError):
            encode_event(object())
        with self.assertRaises(EventValidationError):
            encode_event({"bad": float("nan")})

    def test_encode_event_rejects_multiline_metadata(self) -> None:
        for kw in ({'event': 'a\nb'}, {'id': '1\n2'}, {'id': '1\r2'}):
            with self.subTest(kw=kw):
                with self.assertRaises(EventValidationError):
                    encode_event("x", **kw)
        with self.assertRaises(EventValidationError):
            encode_event("x", event="")
        with self.assertRaises(EventValidationError):
            encode_event("x", id="bad\x00")

    def test_encode_event_rejects_invalid_retry(self) -> None:
        for retry in (-1, True, 1.5, "100"):
            with self.subTest(retry=retry):
                with self.assertRaises(EventValidationError):
                    encode_event("x", retry=retry)  # type: ignore[arg-type]

    def test_encode_event_comments_can_be_string_or_sequence(self) -> None:
        self.assertEqual(
            encode_event("x", comments="one\ntwo"),
            b": one\n: two\ndata: x\n\n",
        )
        self.assertEqual(
            encode_event("x", comments=["a", "b"]),
            b": a\n: b\ndata: x\n\n",
        )
        self.assertEqual(encode_event("x", comments=""), b":\ndata: x\n\n")

    def test_encode_event_rejects_non_string_comments(self) -> None:
        with self.assertRaises(EventValidationError):
            encode_event("x", comments=[1])  # type: ignore[list-item]

    def test_encode_run_event_uses_seq_as_id(self) -> None:
        raw = encode_run_event(sample_event(seq=11))
        decoded = decode_events(raw)[0]
        self.assertEqual(decoded.id, "11")
        self.assertEqual(decoded.event, "node_finished")
        self.assertEqual(RunEvent.from_dict(json.loads(decoded.data)), sample_event(11))

    def test_encode_run_event_supports_retry(self) -> None:
        decoded = decode_events(encode_run_event(sample_event(), retry=2500))[0]
        self.assertEqual(decoded.retry, 2500)

    def test_encode_event_run_event_can_override_metadata(self) -> None:
        decoded = decode_events(
            encode_event(sample_event(3), event="custom", id="abc")
        )[0]
        self.assertEqual((decoded.event, decoded.id), ("custom", "abc"))

    def test_encode_comment_and_heartbeat_helpers(self) -> None:
        self.assertEqual(encode_comment(), b": heartbeat\n\n")
        self.assertEqual(encode_comment("ping\npong"), b": ping\n: pong\n\n")
        self.assertEqual(heartbeat_comment("keep"), b": keep\n\n")
        self.assertEqual(encode_comment(""), b":\n\n")
        self.assertEqual(DEFAULT_HEARTBEAT_COMMENT, "heartbeat")

    def test_encode_comment_normalizes_newlines_and_validates(self) -> None:
        self.assertEqual(encode_comment("a\r\nb\rc"), b": a\n: b\n: c\n\n")
        with self.assertRaises(EventValidationError):
            encode_comment("a\x00b")
        self.assertEqual(encode_comment(""), b":\n\n")


class SSEDecodingTests(unittest.TestCase):
    def test_decode_basic_event(self) -> None:
        events = decode_events(b"event: update\nid: 9\nretry: 2000\ndata: payload\n\n")
        self.assertEqual(
            events,
            [SSEEvent(data="payload", event="update", id="9", retry=2000)],
        )
        self.assertEqual(events[0].event_type, "update")

    def test_decode_multiple_events_in_one_payload(self) -> None:
        raw = b"data: one\n\ndata: two\n\nid: 3\nevent: x\ndata: three\n\n"
        events = decode_events(raw)
        self.assertEqual([item.data for item in events], ["one", "two", "three"])
        self.assertEqual(events[2].event_type, "x")
        self.assertEqual(events[2].id, "3")

    def test_decode_default_event_type_is_message(self) -> None:
        self.assertEqual(SSEEvent(data="x").event_type, "message")
        event = decode_events(b"data: x\n\n")[0]
        self.assertIsNone(event.event)
        self.assertEqual(event.event_type, "message")

    def test_decode_multiline_data(self) -> None:
        event = decode_events(b"data: alpha\ndata: beta\ndata:\ndata: gamma\n\n")[0]
        self.assertEqual(event.data, "alpha\nbeta\n\ngamma")

    def test_decode_strips_only_one_leading_space(self) -> None:
        event = decode_events(b"data:  two spaces\nid:  x\n\n")[0]
        self.assertEqual(event.data, " two spaces")
        self.assertEqual(event.id, " x")

    def test_decode_accepts_missing_colon_field_value(self) -> None:
        event = decode_events(b"data\nevent\nid\nretry\n\n")[0]
        self.assertEqual(event.data, "")
        self.assertEqual(event.event, "")
        self.assertEqual(event.id, "")
        self.assertIsNone(event.retry)

    def test_decode_ignores_unknown_and_blank_fields(self) -> None:
        event = decode_events(b"foo: bar\n\ndata: x\n\n")[0]
        self.assertEqual(event.data, "x")

    def test_decode_comments_are_attached_and_heartbeat_discarded(self) -> None:
        events = decode_events(b": ping\n: pong\n\ndata: x\n: inner\n\n")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].comments, ("inner",))

    def test_decoder_records_last_comments(self) -> None:
        decoder = SSEDecoder()
        self.assertEqual(decoder.feed(b": keepalive\n\n"), [])
        self.assertEqual(decoder.last_comments, ("keepalive",))

    def test_decode_crlf_and_cr_line_endings(self) -> None:
        raw = b"id: 1\r\nevent: e\r\ndata: a\r\ndata: b\r\n\r\nid: 2\rdata: c\r\r"
        events = decode_events(raw)
        self.assertEqual([(item.id, item.event, item.data) for item in events], [
            ("1", "e", "a\nb"),
            ("2", None, "c"),
        ])

    def test_decode_handles_bom_at_start(self) -> None:
        event = decode_events(b"\xef\xbb\xbfdata: x\n\n")[0]
        self.assertEqual(event.data, "x")

    def test_bom_can_be_split_across_chunks(self) -> None:
        decoder = SSEDecoder()
        self.assertEqual(decoder.feed(b"\xef\xbb"), [])
        events = decoder.feed(b"\xbfdata: x\n\n")
        self.assertEqual(events[0].data, "x")

    def test_decode_handles_crlf_split_at_every_boundary(self) -> None:
        raw = b"id: 1\r\ndata: one\r\n\r\ndata: two\r\n\r\n"
        self.assertEqual(decode_chunked(raw, 1), [("1", "one"), ("1", "two")])
        self.assertEqual(decode_chunked(raw, 2), [("1", "one"), ("1", "two")])
        self.assertEqual(decode_chunked(raw, 3), [("1", "one"), ("1", "two")])

    def test_decode_handles_all_two_chunk_splits(self) -> None:
        raw = "id: 7\r\nevent: done\r\ndata: hello\r\ndata: world\r\n\r\n".encode()
        expected = [("7", "done", "hello\nworld")]
        for split in range(len(raw) + 1):
            with self.subTest(split=split):
                decoder = SSEDecoder()
                events = decoder.feed(raw[:split]) + decoder.feed(raw[split:])
                events.extend(decoder.flush())
                self.assertEqual([(e.id, e.event, e.data) for e in events], expected)

    def test_decode_utf8_split_mid_character(self) -> None:
        raw = "data: 你好🌍\n\n".encode("utf-8")
        decoder = SSEDecoder()
        output = []
        for index in range(len(raw)):
            output.extend(decoder.feed(raw[index : index + 1]))
        output.extend(decoder.flush())
        self.assertEqual(output[0].data, "你好🌍")

    def test_decode_utf8_multibyte_through_incremental_decoder(self) -> None:
        raw = "id: 1\ndata: café\n\n".encode("utf-8")
        events = decode_chunked(raw, 2)
        self.assertEqual(events, [("1", "café")])

    def test_decode_rejects_invalid_utf8(self) -> None:
        with self.assertRaises(SSEDecodeError):
            decode_events(b"data: \xff\n\n")

    def test_decode_rejects_truncated_utf8_on_flush(self) -> None:
        decoder = SSEDecoder()
        self.assertEqual(decoder.feed(b"data: \xe4"), [])
        with self.assertRaises(SSEDecodeError):
            decoder.flush()

    def test_decode_rejects_invalid_chunk_type(self) -> None:
        with self.assertRaises(TypeError):
            SSEDecoder().feed(123)  # type: ignore[arg-type]

    def test_decoder_accepts_str_chunks(self) -> None:
        decoder = SSEDecoder()
        self.assertEqual(decoder.feed("data: "), [])
        events = decoder.feed("part\n\n")
        self.assertEqual(events[0].data, "part")

    def test_decoder_keeps_field_state_across_chunks(self) -> None:
        decoder = SSEDecoder()
        self.assertEqual(decoder.feed(b"id: 5\n"), [])
        self.assertEqual(decoder.feed(b"event: x\n"), [])
        self.assertEqual(decoder.feed(b"data: one\n"), [])
        events = decoder.feed(b"data: two\n\n")
        self.assertEqual(
            events,
            [SSEEvent(data="one\ntwo", event="x", id="5")],
        )

    def test_decoder_empty_blocks_do_not_clear_pending_fields(self) -> None:
        decoder = SSEDecoder()
        self.assertEqual(decoder.feed(b"id: 5\n\n"), [])
        events = decoder.feed(b"data: x\n\n")
        self.assertEqual(events[0].id, "5")

    def test_decoder_id_with_nul_is_ignored(self) -> None:
        decoder = SSEDecoder()
        decoder.feed(b"id: bad\x00id\n\n")
        self.assertIsNone(decoder.last_event_id)
        self.assertIsNone(decode_events(b"id: bad\x00id\ndata: x\n\n")[0].id)

    def test_decoder_empty_id_clears_last_event_id(self) -> None:
        decoder = SSEDecoder()
        decoder.feed(b"id: 5\n\n")
        self.assertEqual(decoder.last_event_id, "5")
        decoder.feed(b"id:\n\ndata: x\n\n")
        self.assertIsNone(decoder.last_event_id)

    def test_decoder_retry_parsing(self) -> None:
        decoder = SSEDecoder()
        events = decoder.feed(b"retry: 1500\ndata: x\n\n")
        self.assertEqual(events[0].retry, 1500)
        self.assertEqual(decoder.retry, 1500)
        decoder.feed(b"retry: abc\nretry: -1\ndata: y\n\n")
        self.assertEqual(decoder.retry, 1500)

    def test_decoder_dispatch_at_eof_without_blank_line(self) -> None:
        decoder = SSEDecoder()
        self.assertEqual(decoder.feed(b"id: 4\ndata: tail"), [])
        events = decoder.flush()
        self.assertEqual(events, [SSEEvent(data="tail", id="4")])

    def test_decoder_eof_with_terminal_blank_line_does_not_duplicate(self) -> None:
        decoder = SSEDecoder()
        events = decoder.feed(b"data: x\n")
        self.assertEqual(events, [])
        events = decoder.flush()
        self.assertEqual(len(events), 1)
        self.assertEqual(decoder.flush(), [])

    def test_decoder_reset_clears_state(self) -> None:
        decoder = SSEDecoder()
        decoder.feed(b"id: 5\ndata: partial")
        decoder.reset()
        self.assertIsNone(decoder.last_event_id)
        self.assertIsNone(decoder.retry)
        self.assertEqual(decoder.feed(b"data: fresh\n\n")[0].data, "fresh")

    def test_comment_only_stream_never_emits_events(self) -> None:
        self.assertEqual(decode_events(b": one\n: two\n\n: three\n\n"), [])

    def test_encoded_event_roundtrips_for_chunk_sizes(self) -> None:
        raw = encode_event(
            {"text": "line1\nline2", "emoji": "✨"},
            event="node_finished",
            id="12",
            retry=1000,
            comments="meta",
        )
        for size in (1, 2, 5, len(raw)):
            with self.subTest(size=size):
                decoder = SSEDecoder()
                events = []
                for pos in range(0, len(raw), size):
                    events.extend(decoder.feed(raw[pos : pos + size]))
                events.extend(decoder.flush())
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].id, "12")
                self.assertEqual(events[0].event, "node_finished")
                self.assertEqual(events[0].retry, 1000)
                self.assertEqual(events[0].comments, ("meta",))
                self.assertEqual(json.loads(events[0].data), {"text": "line1\nline2", "emoji": "✨"})

    def test_event_json_helper_parses_data(self) -> None:
        event = SSEEvent(data='{"ok": true}')
        self.assertEqual(event.json(), {"ok": True})
        with self.assertRaises(json.JSONDecodeError):
            SSEEvent(data="nope").json()


class LastEventIdTests(unittest.TestCase):
    def test_parse_raw_header_value(self) -> None:
        self.assertEqual(parse_last_event_id("42"), "42")
        self.assertEqual(parse_last_event_id("  abc  "), "abc")
        self.assertEqual(parse_last_event_id(""), None)
        self.assertEqual(parse_last_event_id("   "), None)

    def test_parse_last_id_from_sse_payload(self) -> None:
        raw = b"id: 1\ndata: a\n\nid: 2\ndata: b\n\n"
        self.assertEqual(parse_last_event_id(raw), "2")

    def test_parse_last_id_respects_crlf_and_cr(self) -> None:
        self.assertEqual(parse_last_event_id("id: 3\r\ndata: a\r\n\r\nid: 4\rdata: b\r\r"), "4")

    def test_parse_last_id_ignores_nul_and_empty_ids(self) -> None:
        self.assertEqual(parse_last_event_id("id: 5\nid: bad\x00id\n\n"), "5")
        self.assertIsNone(parse_last_event_id("id:\n\n"))

    def test_parse_last_id_accepts_bytes_utf8_and_rejects_invalid(self) -> None:
        self.assertEqual(parse_last_event_id("id: é\n\n".encode("utf-8")), "é")
        with self.assertRaises(SSEDecodeError):
            parse_last_event_id(b"\xff")
        with self.assertRaises(TypeError):
            parse_last_event_id(5)  # type: ignore[arg-type]

    def test_parse_last_event_seq_parses_numeric_values(self) -> None:
        self.assertEqual(parse_last_event_seq("0"), 0)
        self.assertEqual(parse_last_event_seq("17"), 17)
        self.assertEqual(parse_last_event_seq("id: 9\n\n"), 9)
        self.assertIsNone(parse_last_event_seq(""))

    def test_parse_last_event_seq_rejects_non_numeric_or_negative(self) -> None:
        for raw in ("abc", "-1", "id: -3\n\n"):
            with self.subTest(raw=raw):
                with self.assertRaises(EventValidationError):
                    parse_last_event_seq(raw)


def decode_chunked(raw: bytes, size: int) -> list[tuple[str | None, str]]:
    decoder = SSEDecoder()
    events = []
    for pos in range(0, len(raw), size):
        events.extend(decoder.feed(raw[pos : pos + size]))
    events.extend(decoder.flush())
    return [(item.id, item.data) for item in events]


if __name__ == "__main__":
    unittest.main()
