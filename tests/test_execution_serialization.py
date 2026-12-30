"""Standard-library tests for canonical task-envelope serialization."""

from __future__ import annotations

import json
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.execution import (
    COMPRESSION_MAGIC,
    MAX_ENVELOPE_BYTES,
    ChecksumMismatchError,
    DecompressionLimitError,
    DuplicateKeyError,
    EnvelopeCompressionError,
    EnvelopeSerializationError,
    EnvelopeSizeError,
    EnvelopeValidationError,
    Priority,
    TaskEnvelope,
    UnsupportedSchemaVersionError,
    canonical_json,
    compute_checksum,
    decode_envelope,
    decode_from_bytes,
    encode_envelope,
    encode_to_bytes,
    envelope_from_dict,
    envelope_to_dict,
    parse_canonical_json,
    verify_checksum,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def make_task(**overrides: Any) -> TaskEnvelope:
    values: dict[str, Any] = {
        "task_id": "task-1",
        "workflow_id": "wf-1",
        "run_id": "run-1",
        "node_id": "node-1",
        "payload": {"message": "héllo", "count": 3, "nested": [1, None, True]},
        "headers": {"Content-Type": "application/json"},
        "priority": Priority.HIGH,
        "attempt": 2,
        "max_attempts": 5,
        "created_at": NOW,
        "deadline": NOW + timedelta(minutes=5),
        "fencing_token": 9,
        "tenant_id": "tenant-1",
        "trace_id": "trace-1",
        "span_id": "span-1",
    }
    values.update(overrides)
    return TaskEnvelope(**values)


class CanonicalJsonTests(unittest.TestCase):
    def test_canonical_json_sorts_keys_and_uses_compact_utf8(self) -> None:
        encoded = canonical_json({"z": "é", "a": {"b": 1, "c": 2}, "m": [1, 2]})
        self.assertEqual(encoded, '{"a":{"b":1,"c":2},"m":[1,2],"z":"é"}')
        self.assertNotIn(" ", encoded)
        self.assertIn("é", encoded)

    def test_canonical_json_rejects_non_finite_numbers(self) -> None:
        for value in (float("nan"), float("inf"), float("-inf"), {"x": float("nan")}):
            with self.subTest(value=value):
                with self.assertRaises(EnvelopeSerializationError):
                    canonical_json(value)

    def test_canonical_json_rejects_non_json_values_and_keys(self) -> None:
        for value in (object(), {1: "x"}, [object()], {"x": {1, 2}}):
            with self.subTest(value=value):
                with self.assertRaises(EnvelopeSerializationError):
                    canonical_json(value)

    def test_parse_canonical_json_rejects_duplicate_keys_at_any_depth(self) -> None:
        documents = [
            '{"a":1,"a":2}',
            '{"outer":{"x":1,"x":2}}',
            '{"list":[{"dup":1,"dup":2}]}',
        ]
        for text in documents:
            with self.subTest(text=text):
                with self.assertRaises(DuplicateKeyError):
                    parse_canonical_json(text)

    def test_parse_canonical_json_rejects_non_finite_constants(self) -> None:
        for text in ('{"x":NaN}', '{"x":Infinity}', '{"x":-Infinity}', '{"x":1e999}'):
            with self.subTest(text=text):
                with self.assertRaises(EnvelopeSerializationError):
                    parse_canonical_json(text)

    def test_parse_canonical_json_rejects_malformed_input(self) -> None:
        for text in ("", "{", "[1,]", "not-json"):
            with self.subTest(text=text):
                with self.assertRaises(EnvelopeSerializationError):
                    parse_canonical_json(text)

    def test_parse_canonical_json_rejects_non_string_input(self) -> None:
        for value in (b"{}", {}, None):
            with self.subTest(value=value):
                with self.assertRaises(EnvelopeSerializationError):
                    parse_canonical_json(value)  # type: ignore[arg-type]


class EnvelopeWireFormatTests(unittest.TestCase):
    def test_envelope_to_dict_has_expected_fields_and_checksum(self) -> None:
        envelope = make_task()
        document = envelope_to_dict(envelope)
        self.assertEqual(document["schema_version"], 1)
        self.assertEqual(document["created_at"], "2026-01-01T12:00:00Z")
        self.assertEqual(document["deadline"], "2026-01-01T12:05:00Z")
        self.assertEqual(document["priority"], int(Priority.HIGH))
        self.assertEqual(document["payload"]["message"], "héllo")
        self.assertEqual(document["checksum"], compute_checksum(envelope))
        self.assertTrue(verify_checksum(envelope))

    def test_envelope_to_dict_can_omit_checksum(self) -> None:
        envelope = make_task()
        document = envelope_to_dict(envelope, include_checksum=False)
        self.assertNotIn("checksum", document)
        with_checksum = envelope_to_dict(envelope, include_checksum=True)
        self.assertEqual(document, {key: value for key, value in with_checksum.items() if key != "checksum"})

    def test_envelope_to_dict_rejects_wrong_type(self) -> None:
        with self.assertRaises(EnvelopeSerializationError):
            envelope_to_dict({})  # type: ignore[arg-type]

    def test_encode_envelope_is_canonical_and_has_no_checksum_when_requested(self) -> None:
        envelope = make_task()
        encoded = encode_envelope(envelope)
        self.assertEqual(encoded, canonical_json(envelope_to_dict(envelope)))
        self.assertNotIn(" ", encoded)
        unchecksummed = encode_envelope(envelope, include_checksum=False)
        self.assertNotIn('"checksum"', unchecksummed)

    def test_decode_envelope_round_trip_preserves_every_field(self) -> None:
        envelope = make_task()
        decoded = decode_envelope(encode_envelope(envelope))
        self.assertEqual(decoded, envelope)
        self.assertEqual(decoded.checksum, envelope.checksum)
        self.assertEqual(decoded.created_at.tzinfo, timezone.utc)
        self.assertEqual(decoded.deadline, envelope.deadline)

    def test_round_trip_without_deadline_and_optional_fields(self) -> None:
        envelope = TaskEnvelope(
            task_id="task-1",
            workflow_id="wf-1",
            run_id="run-1",
            node_id="node-1",
            created_at=NOW,
            deadline=None,
            tenant_id=None,
            trace_id=None,
            span_id=None,
        )
        decoded = decode_envelope(encode_envelope(envelope))
        self.assertEqual(decoded, envelope)
        self.assertIsNone(decoded.deadline)
        self.assertIsNone(decoded.tenant_id)

    def test_decode_envelope_rejects_missing_checksum(self) -> None:
        document = envelope_to_dict(make_task(), include_checksum=False)
        with self.assertRaises(EnvelopeSerializationError) as context:
            envelope_from_dict(document)
        self.assertEqual(context.exception.reason, "missing_checksum")

    def test_decode_envelope_rejects_missing_required_fields(self) -> None:
        document = envelope_to_dict(make_task())
        del document["payload"]
        with self.assertRaises(EnvelopeSerializationError) as context:
            envelope_from_dict(document)
        self.assertEqual(context.exception.reason, "missing_fields")

    def test_decode_envelope_rejects_unknown_fields(self) -> None:
        document = envelope_to_dict(make_task())
        document["extra"] = "value"
        with self.assertRaises(EnvelopeSerializationError) as context:
            envelope_from_dict(document)
        self.assertEqual(context.exception.reason, "unknown_fields")

    def test_decode_envelope_rejects_non_object_documents(self) -> None:
        for value in ([], "x", 1, None):
            with self.subTest(value=value):
                with self.assertRaises(EnvelopeSerializationError):
                    envelope_from_dict(value)

    def test_decode_envelope_rejects_naive_and_malformed_timestamps(self) -> None:
        for field, value in (
            ("created_at", "2026-01-01T12:00:00"),
            ("created_at", "not-a-date"),
            ("created_at", "2026-01-01T12:00:00+00:00junk"),
            ("deadline", "2026-01-01T12:00:00"),
            ("deadline", 123),
        ):
            with self.subTest(field=field, value=value):
                document = envelope_to_dict(make_task())
                document[field] = value
                # Recompute checksum so timestamp parsing is reached.
                document.pop("checksum")
                body = canonical_json(document)
                import hashlib

                document["checksum"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
                with self.assertRaises(EnvelopeSerializationError):
                    envelope_from_dict(document)

    def test_decode_envelope_rejects_duplicate_keys(self) -> None:
        encoded = encode_envelope(make_task())
        tampered = encoded[:-1] + ',"task_id":"other"}'
        with self.assertRaises(DuplicateKeyError):
            decode_envelope(tampered)

    def test_decode_envelope_enforces_utf8_byte_limit(self) -> None:
        encoded = encode_envelope(make_task())
        limit = len(encoded.encode("utf-8")) - 1
        with self.assertRaises(EnvelopeSizeError):
            decode_envelope(encoded, max_bytes=limit)

    def test_decode_envelope_rejects_invalid_limit(self) -> None:
        for limit in (0, -1, True, "10"):
            with self.subTest(limit=limit):
                with self.assertRaises(EnvelopeSerializationError):
                    decode_envelope("{}", max_bytes=limit)  # type: ignore[arg-type]

    def test_checksum_tamper_is_detected(self) -> None:
        document = envelope_to_dict(make_task())
        document["payload"]["message"] = "tampered"
        with self.assertRaises(ChecksumMismatchError) as context:
            envelope_from_dict(document)
        self.assertEqual(context.exception.code, "ENVELOPE_CHECKSUM_MISMATCH")

    def test_checksum_field_tamper_is_detected(self) -> None:
        document = envelope_to_dict(make_task())
        document["checksum"] = "0" * 64
        with self.assertRaises(ChecksumMismatchError):
            envelope_from_dict(document)

    def test_direct_envelope_checksum_mismatch_is_rejected(self) -> None:
        original = make_task()
        with self.assertRaises(EnvelopeValidationError):
            TaskEnvelope(
                task_id="task-1",
                workflow_id="wf-1",
                run_id="run-1",
                node_id="node-1",
                created_at=NOW,
                checksum="0" * 64,
            )
        self.assertTrue(verify_checksum(original))

    def test_verify_checksum_false_for_missing_or_wrong_input(self) -> None:
        envelope = make_task()
        object.__setattr__(envelope, "checksum", None)
        self.assertFalse(verify_checksum(envelope))
        with self.assertRaises(EnvelopeSerializationError):
            verify_checksum(None)  # type: ignore[arg-type]
        with self.assertRaises(EnvelopeSerializationError):
            compute_checksum("not-an-envelope")  # type: ignore[arg-type]

    def test_schema_version_newer_raises_forward_compat_error(self) -> None:
        document = envelope_to_dict(make_task())
        document["schema_version"] = 2
        with self.assertRaises(UnsupportedSchemaVersionError) as context:
            envelope_from_dict(document)
        self.assertTrue(context.exception.forward)
        self.assertEqual(context.exception.code, "ENVELOPE_UNSUPPORTED_SCHEMA_VERSION")

    def test_schema_version_older_or_invalid_is_rejected(self) -> None:
        for version in (0, -1, "1", True, None):
            with self.subTest(version=version):
                document = envelope_to_dict(make_task())
                document["schema_version"] = version
                with self.assertRaises(UnsupportedSchemaVersionError):
                    envelope_from_dict(document)

    def test_priority_and_payload_are_revalidated_after_checksum(self) -> None:
        document = envelope_to_dict(make_task())
        document["priority"] = "high"
        document.pop("checksum")
        body = canonical_json(document)
        import hashlib

        document["checksum"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
        with self.assertRaises(EnvelopeValidationError):
            envelope_from_dict(document)


class EnvelopeBytesAndCompressionTests(unittest.TestCase):
    def test_encode_to_bytes_and_decode_from_bytes_round_trip(self) -> None:
        envelope = make_task()
        raw = encode_to_bytes(envelope)
        self.assertIsInstance(raw, bytes)
        self.assertFalse(raw.startswith(COMPRESSION_MAGIC))
        self.assertEqual(decode_from_bytes(raw), envelope)

    def test_decode_from_bytes_accepts_bytearray_and_memoryview(self) -> None:
        raw = encode_to_bytes(make_task())
        self.assertEqual(decode_from_bytes(bytearray(raw)), decode_from_bytes(raw))
        self.assertEqual(decode_from_bytes(memoryview(raw)), decode_from_bytes(raw))

    def test_compressed_round_trip_uses_magic_prefix(self) -> None:
        envelope = make_task()
        compressed = encode_to_bytes(envelope, compress=True)
        self.assertTrue(compressed.startswith(COMPRESSION_MAGIC))
        self.assertLess(len(compressed), len(encode_to_bytes(envelope)))
        self.assertEqual(decode_from_bytes(compressed), envelope)

    def test_compressed_payload_is_valid_zlib_after_magic(self) -> None:
        compressed = encode_to_bytes(make_task(), compress=True)
        decompressed = zlib.decompress(compressed[len(COMPRESSION_MAGIC) :])
        self.assertEqual(decode_from_bytes(decompressed), decode_from_bytes(compressed))

    def test_decode_from_bytes_rejects_wrong_input_type(self) -> None:
        for value in ("text", 123, None):
            with self.subTest(value=value):
                with self.assertRaises(EnvelopeSerializationError):
                    decode_from_bytes(value)  # type: ignore[arg-type]

    def test_decode_from_bytes_rejects_invalid_utf8(self) -> None:
        with self.assertRaises(EnvelopeSerializationError) as context:
            decode_from_bytes(b"\xff\xfe")
        self.assertEqual(context.exception.reason, "invalid_utf8")

    def test_wire_size_limit_is_enforced_before_decode(self) -> None:
        raw = encode_to_bytes(make_task())
        with self.assertRaises(EnvelopeSizeError):
            decode_from_bytes(raw, max_bytes=len(raw) - 1)

    def test_encode_enforces_wire_and_decompressed_limits(self) -> None:
        envelope = make_task()
        with self.assertRaises(EnvelopeSizeError):
            encode_to_bytes(envelope, max_bytes=10)
        with self.assertRaises(EnvelopeSizeError):
            encode_to_bytes(envelope, max_decompressed_bytes=10)

    def test_compressed_wire_limit_is_enforced_after_compression(self) -> None:
        envelope = make_task()
        compressed = encode_to_bytes(envelope, compress=True)
        with self.assertRaises(EnvelopeSizeError):
            encode_to_bytes(
                envelope,
                compress=True,
                max_bytes=len(compressed) - 1,
            )

    def test_zip_bomb_decompression_cap_is_enforced(self) -> None:
        envelope = make_task(payload={"blob": "A" * 200_000})
        compressed = encode_to_bytes(envelope, compress=True)
        with self.assertRaises(DecompressionLimitError) as context:
            decode_from_bytes(compressed, max_decompressed_bytes=1024)
        self.assertEqual(context.exception.limit, 1024)

    def test_crafted_zip_bomb_beyond_cap_is_rejected(self) -> None:
        bomb = COMPRESSION_MAGIC + zlib.compress(b"A" * 5_000_000)
        with self.assertRaises(DecompressionLimitError):
            decode_from_bytes(bomb, max_bytes=10_000_000, max_decompressed_bytes=4096)

    def test_malformed_compressed_payload_is_rejected(self) -> None:
        with self.assertRaises(EnvelopeCompressionError):
            decode_from_bytes(COMPRESSION_MAGIC + b"not-zlib")

    def test_truncated_compressed_payload_is_rejected(self) -> None:
        compressed = encode_to_bytes(make_task(), compress=True)
        with self.assertRaises(EnvelopeCompressionError):
            decode_from_bytes(compressed[:-4])

    def test_compressed_payload_with_trailing_bytes_is_rejected(self) -> None:
        compressed = encode_to_bytes(make_task(), compress=True)
        with self.assertRaises(EnvelopeCompressionError):
            decode_from_bytes(compressed + b"trailing")

    def test_compressed_wire_limit_rejects_large_bomb_before_decompression(self) -> None:
        bomb = COMPRESSION_MAGIC + zlib.compress(b"A" * 5_000_000)
        with self.assertRaises(EnvelopeSizeError):
            decode_from_bytes(bomb, max_bytes=16, max_decompressed_bytes=100)

    def test_max_envelope_default_is_positive_and_consistent(self) -> None:
        self.assertGreater(MAX_ENVELOPE_BYTES, 1024)
        self.assertGreater(encode_to_bytes(make_task()).__len__(), 0)


if __name__ == "__main__":
    unittest.main()
