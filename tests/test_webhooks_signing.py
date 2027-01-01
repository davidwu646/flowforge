"""Tests for HMAC signing, verification, tolerance, and rotation."""

from __future__ import annotations

import hashlib
import hmac
import json
import unittest
from datetime import datetime, timezone

from flowforge.webhooks import (
    DEFAULT_TOLERANCE_SECONDS,
    SIGNATURE_HEADER,
    SignatureError,
    WebhookValidationError,
    canonical_json,
    canonical_json_bytes,
    compute_signature,
    format_signature_header,
    parse_signature_header,
    sign,
    sign_with_rotation,
    verify,
    verify_signature,
    verify_signature_or_raise,
)

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
TS = int(NOW.timestamp())
SECRET = "whsec_current"
PREVIOUS = "whsec_previous"
BODY = b'{"event":"workflow.created","id":"ev-1"}'


class CanonicalJsonTests(unittest.TestCase):
    def test_sorted_compact_utf8_json(self) -> None:
        self.assertEqual(canonical_json({"b": 1, "a": 2}), '{"a":2,"b":1}')
        self.assertEqual(canonical_json_bytes({"b": 1, "a": 2}), b'{"a":2,"b":1}')
        self.assertEqual(canonical_json({"z": "caf\u00e9"}), '{"z":"caf\u00e9"}'.encode("utf-8").decode("utf-8"))

    def test_nested_ordering(self) -> None:
        value = {"z": {"b": 1, "a": 2}, "a": [{"d": 4, "c": 3}]}
        self.assertEqual(canonical_json(value), '{"a":[{"c":3,"d":4}],"z":{"a":2,"b":1}}')

    def test_rejects_non_mapping_nan_infinity_and_cycles(self) -> None:
        for value in ([], "text", None):
            with self.assertRaises(WebhookValidationError):
                canonical_json(value)  # type: ignore[arg-type]
        for value in ({"x": float("nan")}, {"x": float("inf")}):
            with self.assertRaises(WebhookValidationError):
                canonical_json(value)
        cyclic: dict[str, object] = {}
        cyclic["self"] = cyclic
        with self.assertRaises(WebhookValidationError):
            canonical_json(cyclic)


class SignatureComputationTests(unittest.TestCase):
    def test_matches_reference_hmac(self) -> None:
        expected = hmac.new(
            SECRET.encode("utf-8"),
            f"{TS}.".encode("ascii") + BODY,
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(compute_signature(SECRET, TS, BODY), expected)
        self.assertEqual(len(expected), 64)

    def test_accepts_str_and_bytearray_bodies(self) -> None:
        self.assertEqual(
            compute_signature(SECRET, TS, BODY.decode("utf-8")),
            compute_signature(SECRET, TS, bytearray(BODY)),
        )

    def test_timestamp_changes_signature(self) -> None:
        self.assertNotEqual(
            compute_signature(SECRET, TS, BODY),
            compute_signature(SECRET, TS + 1, BODY),
        )

    def test_invalid_secret_and_timestamp_rejected(self) -> None:
        for secret in ("", "   ", None, 123, "x" * 5000):
            with self.subTest(secret=secret):
                with self.assertRaises(WebhookValidationError):
                    compute_signature(secret, TS, BODY)  # type: ignore[arg-type]
        for timestamp in (-1, True, "123", 1.5):
            with self.subTest(timestamp=timestamp):
                with self.assertRaises(WebhookValidationError):
                    compute_signature(SECRET, timestamp, BODY)  # type: ignore[arg-type]

    def test_sign_header_format(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        expected_digest = compute_signature(SECRET, TS, BODY)
        self.assertEqual(header, f"t={TS},v1={expected_digest}")
        self.assertEqual(SIGNATURE_HEADER, "X-FlowForge-Signature")

    def test_sign_accepts_datetime_and_current_time(self) -> None:
        header = sign(BODY, SECRET, timestamp=NOW)
        self.assertTrue(header.startswith(f"t={TS},v1="))
        current = sign(BODY, SECRET, timestamp=datetime.now(timezone.utc))
        self.assertTrue(current.startswith("t="))

    def test_sign_rejects_bad_body(self) -> None:
        with self.assertRaises(WebhookValidationError):
            sign(123, SECRET, timestamp=TS)  # type: ignore[arg-type]


class SignatureParsingTests(unittest.TestCase):
    def test_parse_multiple_signatures_deduplicates(self) -> None:
        first = compute_signature(SECRET, TS, BODY)
        header = f"t={TS},v1={first},v1={first.upper()}"
        timestamp, signatures = parse_signature_header(header)
        self.assertEqual(timestamp, TS)
        self.assertEqual(signatures, (first,))

    def test_parse_rejects_malformed_headers(self) -> None:
        digest = "a" * 64
        bad_headers = (
            None,
            "",
            "   ",
            "garbage",
            f"v1={digest}",
            "t=123",
            "t=abc,v1=" + digest,
            "t=-1,v1=" + digest,
            "t=123,v1=nothex",
            "t=123,v1=" + "a" * 63,
            "t=123,v1=" + "g" * 64,
            f"t=123,t=124,v1={digest}",
            f"t=123,v1={digest},bad",
            f"t=123,=value,v1={digest}",
            "t=123,v2=" + digest,
            "x" * 5000,
        )
        for header in bad_headers:
            with self.subTest(header=header):
                with self.assertRaises(SignatureError):
                    parse_signature_header(header)

    def test_format_signature_header_validation(self) -> None:
        digest = "a" * 64
        self.assertEqual(format_signature_header(TS, [digest]), f"t={TS},v1={digest}")
        self.assertEqual(
            format_signature_header(TS, [digest, "b" * 64]),
            f"t={TS},v1={digest},v1={'b' * 64}",
        )
        for signatures in ([], ["short"], ["G" * 64], [digest, "bad"]):
            with self.subTest(signatures=signatures):
                with self.assertRaises(WebhookValidationError):
                    format_signature_header(TS, signatures)


class SignatureVerificationTests(unittest.TestCase):
    def test_valid_signature_verifies(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        self.assertTrue(verify_signature(BODY, header, SECRET, now=NOW))
        verified = verify_signature_or_raise(BODY, header, SECRET, now=NOW)
        self.assertEqual(verified.timestamp, TS)
        self.assertEqual(verified.signatures, (compute_signature(SECRET, TS, BODY),))
        self.assertTrue(verified.age_seconds > 0)

    def test_verify_accepts_bytes_secret_and_naive_now(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        self.assertTrue(verify_signature(BODY, header, SECRET.encode("utf-8"), now=NOW))
        self.assertTrue(verify_signature(BODY, header, SECRET, now=datetime(2027, 1, 1, 12, 0)))

    def test_tampered_body_fails(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        self.assertFalse(verify_signature(BODY + b" ", header, SECRET, now=NOW))
        with self.assertRaises(SignatureError) as caught:
            verify_signature_or_raise(BODY + b" ", header, SECRET, now=NOW)
        self.assertEqual(caught.exception.reason, "invalid_signature")

    def test_wrong_secret_fails(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        self.assertFalse(verify_signature(BODY, header, "wrong", now=NOW))

    def test_tampered_digest_fails(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        digest = compute_signature(SECRET, TS, BODY)
        replacement = ("0" if digest[0] != "0" else "1") + digest[1:]
        self.assertFalse(
            verify_signature(BODY, f"t={TS},v1={replacement}", SECRET, now=NOW)
        )

    def test_tampered_timestamp_fails(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        digest = compute_signature(SECRET, TS, BODY)
        self.assertFalse(
            verify_signature(BODY, f"t={TS + 1},v1={digest}", SECRET, now=NOW)
        )

    def test_tolerance_boundaries(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        self.assertTrue(
            verify_signature(BODY, header, SECRET, now=TS + DEFAULT_TOLERANCE_SECONDS)
        )
        self.assertFalse(
            verify_signature(BODY, header, SECRET, now=TS + DEFAULT_TOLERANCE_SECONDS + 1)
        )
        self.assertTrue(verify_signature(BODY, header, SECRET, now=TS - 300))
        self.assertFalse(verify_signature(BODY, header, SECRET, now=TS - 301))

    def test_custom_tolerance_and_zero_tolerance(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        self.assertTrue(verify_signature(BODY, header, SECRET, now=TS + 5, tolerance_seconds=5))
        self.assertFalse(verify_signature(BODY, header, SECRET, now=TS + 6, tolerance_seconds=5))
        self.assertTrue(verify_signature(BODY, header, SECRET, now=TS, tolerance_seconds=0))
        self.assertFalse(verify_signature(BODY, header, SECRET, now=TS + 1, tolerance_seconds=0))

    def test_expiry_raises_structured_error(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        with self.assertRaises(SignatureError) as caught:
            verify_signature_or_raise(BODY, header, SECRET, now=TS + 1000, tolerance_seconds=300)
        self.assertEqual(caught.exception.reason, "timestamp_out_of_tolerance")
        self.assertEqual(caught.exception.timestamp, TS)
        self.assertEqual(caught.exception.details["age_seconds"], 1000)

    def test_invalid_tolerance_and_secret_raise(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        for tolerance in (-1, True, "300", float("nan")):
            with self.subTest(tolerance=tolerance):
                with self.assertRaises(WebhookValidationError):
                    verify_signature_or_raise(BODY, header, SECRET, now=NOW, tolerance_seconds=tolerance)  # type: ignore[arg-type]
        with self.assertRaises(WebhookValidationError):
            verify_signature_or_raise(BODY, header, "", now=NOW)

    def test_verify_returns_false_for_malformed_header(self) -> None:
        self.assertFalse(verify_signature(BODY, "bad", SECRET, now=NOW))
        self.assertFalse(verify(BODY, "bad", SECRET, now=NOW))

    def test_multiple_signatures_one_matching(self) -> None:
        wrong = compute_signature("wrong", TS, BODY)
        right = compute_signature(SECRET, TS, BODY)
        header = f"t={TS},v1={wrong},v1={right}"
        self.assertTrue(verify_signature(BODY, header, SECRET, now=NOW))

    def test_rotation_verifies_current_and_previous(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS, previous_secret=PREVIOUS)
        timestamp, signatures = parse_signature_header(header)
        self.assertEqual(timestamp, TS)
        self.assertEqual(len(signatures), 2)
        self.assertTrue(verify_signature(BODY, header, SECRET, now=NOW))
        self.assertTrue(
            verify_signature(BODY, header, SECRET, now=NOW, previous_secret=PREVIOUS)
        )
        self.assertFalse(
            verify_signature(BODY, header, "other", now=NOW)
        )

    def test_previous_secret_only_accepts_valid_digest(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS, previous_secret=PREVIOUS)
        self.assertTrue(verify_signature(BODY, header, "wrong-current", now=NOW, previous_secret=PREVIOUS))

    def test_rotation_window_controls_previous_signature(self) -> None:
        during = sign_with_rotation(
            BODY,
            SECRET,
            timestamp=TS,
            previous_secret=PREVIOUS,
            rotation_until=NOW,
            now=NOW,
        )
        self.assertEqual(len(parse_signature_header(during)[1]), 2)
        after = sign_with_rotation(
            BODY,
            SECRET,
            timestamp=TS,
            previous_secret=PREVIOUS,
            rotation_until=NOW,
            now=NOW.replace(hour=13),
        )
        self.assertEqual(len(parse_signature_header(after)[1]), 1)
        forced = sign_with_rotation(
            BODY,
            SECRET,
            timestamp=TS,
            previous_secret=PREVIOUS,
            rotation_until=NOW,
            now=NOW.replace(hour=13),
            emit_previous=True,
        )
        self.assertEqual(len(parse_signature_header(forced)[1]), 2)

    def test_identical_secrets_emit_single_signature(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS, previous_secret=SECRET)
        self.assertEqual(len(parse_signature_header(header)[1]), 1)

    def test_signature_over_canonical_event_json(self) -> None:
        payload = {"z": 1, "a": 2}
        body = canonical_json_bytes(payload)
        header = sign(body, SECRET, timestamp=TS)
        self.assertTrue(verify_signature(body, header, SECRET, now=NOW))
        self.assertEqual(body, json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))

    def test_constant_time_compare_path_is_used(self) -> None:
        header = sign(BODY, SECRET, timestamp=TS)
        original = hmac.compare_digest
        calls: list[tuple[object, object]] = []

        def recording_compare(left: object, right: object) -> bool:
            calls.append((left, right))
            return original(left, right)  # type: ignore[arg-type]

        hmac.compare_digest = recording_compare  # type: ignore[assignment]
        try:
            self.assertTrue(verify_signature(BODY, header, SECRET, now=NOW))
        finally:
            hmac.compare_digest = original  # type: ignore[assignment]
        self.assertGreaterEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
