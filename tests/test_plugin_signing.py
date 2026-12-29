"""Tests for HMAC-SHA256 plugin manifest signing helpers."""

from __future__ import annotations

import unittest

from flowforge.plugins.integrity import IntegrityError
from flowforge.plugins.signing import (
    MIN_KEY_LENGTH,
    SIGNATURE_PREFIX,
    SIGNATURE_VERSION,
    SigningError,
    parse_signature,
    sign_manifest,
    validate_key,
    verify_signature,
    verify_with_keys,
)


class SigningKeyTests(unittest.TestCase):
    def test_minimum_key_length_constant(self) -> None:
        self.assertEqual(MIN_KEY_LENGTH, 16)

    def test_validate_key_accepts_minimum_length(self) -> None:
        key = b"k" * 16
        self.assertEqual(validate_key(key), key)

    def test_validate_key_rejects_short_bytes(self) -> None:
        with self.assertRaisesRegex(SigningError, "at least 16 bytes"):
            validate_key(b"short")

    def test_validate_key_rejects_non_bytes(self) -> None:
        with self.assertRaisesRegex(SigningError, "must be bytes"):
            validate_key("a-string-long-enough")  # type: ignore[arg-type]
        with self.assertRaisesRegex(SigningError, "must be bytes"):
            validate_key(bytearray(b"k" * 16))  # type: ignore[arg-type]

    def test_validate_key_respects_custom_name(self) -> None:
        with self.assertRaisesRegex(SigningError, "keys\\[2\\] must be at least"):
            validate_key(b"short", name="keys[2]")


class SignatureFormatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.key = b"0123456789abcdef"
        self.payload = {"name": "sample-plugin", "version": "1.0.0"}

    def test_signature_uses_v1_prefix(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        self.assertTrue(signature.startswith(SIGNATURE_PREFIX))
        self.assertEqual(SIGNATURE_PREFIX, "v1:")
        self.assertEqual(SIGNATURE_VERSION, "v1")

    def test_signature_contains_64_lowercase_hex_chars(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        version, digest = signature.split(":", 1)
        self.assertEqual(version, "v1")
        self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_parse_signature_accepts_uppercase_hex(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        version, digest = signature.split(":", 1)
        parsed_version, parsed_digest = parse_signature(f"v1:{digest.upper()}")
        self.assertEqual(parsed_version, "v1")
        self.assertEqual(parsed_digest, digest)

    def test_parse_signature_rejects_missing_separator(self) -> None:
        with self.assertRaisesRegex(SigningError, "v1:<hex>"):
            parse_signature("a" * 64)

    def test_parse_signature_rejects_unsupported_version(self) -> None:
        with self.assertRaisesRegex(SigningError, "Unsupported signature version"):
            parse_signature(f"v2:{'a' * 64}")

    def test_parse_signature_rejects_short_hex(self) -> None:
        with self.assertRaisesRegex(SigningError, "64 hexadecimal"):
            parse_signature("v1:abcd")

    def test_parse_signature_rejects_non_hex(self) -> None:
        with self.assertRaisesRegex(SigningError, "64 hexadecimal"):
            parse_signature("v1:" + "g" * 64)

    def test_parse_signature_rejects_extra_colon(self) -> None:
        with self.assertRaisesRegex(SigningError, "64 hexadecimal"):
            parse_signature(f"v1:{'a' * 64}:extra")

    def test_parse_signature_rejects_empty_string(self) -> None:
        with self.assertRaisesRegex(SigningError, "v1:<hex>"):
            parse_signature("")

    def test_parse_signature_rejects_non_string(self) -> None:
        with self.assertRaisesRegex(SigningError, "must be a string"):
            parse_signature(123)  # type: ignore[arg-type]


class SignAndVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.key = b"0123456789abcdef"
        self.other_key = b"fedcba9876543210"
        self.payload = {
            "name": "sample-plugin",
            "version": "1.0.0",
            "capabilities": ["network"],
        }

    def test_sign_manifest_produces_deterministic_signature(self) -> None:
        first = sign_manifest(self.payload, self.key)
        second = sign_manifest(self.payload, self.key)
        self.assertEqual(first, second)

    def test_sign_manifest_is_key_order_independent(self) -> None:
        reordered = {
            "capabilities": ["network"],
            "version": "1.0.0",
            "name": "sample-plugin",
        }
        self.assertEqual(
            sign_manifest(self.payload, self.key),
            sign_manifest(reordered, self.key),
        )

    def test_verify_signature_accepts_valid_signature(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        self.assertTrue(verify_signature(self.payload, signature, self.key))

    def test_verify_signature_is_order_independent(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        reordered = {
            "version": "1.0.0",
            "name": "sample-plugin",
            "capabilities": ["network"],
        }
        self.assertTrue(verify_signature(reordered, signature, self.key))

    def test_verify_signature_detects_payload_tampering(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        tampered = dict(self.payload)
        tampered["version"] = "1.0.1"
        self.assertFalse(verify_signature(tampered, signature, self.key))

    def test_verify_signature_detects_nested_payload_tampering(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        tampered = dict(self.payload)
        tampered["capabilities"] = ["network", "filesystem"]
        self.assertFalse(verify_signature(tampered, signature, self.key))

    def test_verify_signature_detects_signature_tampering(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        version, digest = signature.split(":", 1)
        flipped = "0" if digest[0] != "0" else "1"
        tampered = f"{version}:{flipped}{digest[1:]}"
        self.assertFalse(verify_signature(self.payload, tampered, self.key))

    def test_verify_signature_rejects_wrong_key(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        self.assertFalse(verify_signature(self.payload, signature, self.other_key))

    def test_verify_signature_accepts_uppercase_signature_hex(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        version, digest = signature.split(":", 1)
        self.assertTrue(
            verify_signature(self.payload, f"{version}:{digest.upper()}", self.key)
        )

    def test_verify_signature_rejects_malformed_signature(self) -> None:
        with self.assertRaises(SigningError):
            verify_signature(self.payload, "not-a-signature", self.key)

    def test_verify_signature_rejects_invalid_key(self) -> None:
        signature = sign_manifest(self.payload, self.key)
        with self.assertRaisesRegex(SigningError, "at least 16 bytes"):
            verify_signature(self.payload, signature, b"short")

    def test_sign_manifest_rejects_short_key(self) -> None:
        with self.assertRaisesRegex(SigningError, "at least 16 bytes"):
            sign_manifest(self.payload, b"tiny")

    def test_sign_manifest_rejects_non_json_payload_value(self) -> None:
        with self.assertRaisesRegex(SigningError, "Manifest payload is invalid"):
            sign_manifest({"bad": object()}, self.key)

    def test_sign_manifest_rejects_non_mapping_payload(self) -> None:
        with self.assertRaisesRegex(SigningError, "Manifest payload is invalid"):
            sign_manifest(["not", "a", "dict"], self.key)  # type: ignore[arg-type]

    def test_sign_manifest_rejects_non_finite_payload_value(self) -> None:
        with self.assertRaisesRegex(SigningError, "Manifest payload is invalid"):
            sign_manifest({"score": float("nan")}, self.key)

    def test_sign_manifest_wraps_integrity_error(self) -> None:
        with self.assertRaises(SigningError) as context:
            sign_manifest({"bad": object()}, self.key)
        self.assertIsInstance(context.exception.__cause__, IntegrityError)

    def test_different_payloads_produce_different_signatures(self) -> None:
        first = sign_manifest({"name": "one"}, self.key)
        second = sign_manifest({"name": "two"}, self.key)
        self.assertNotEqual(first, second)

    def test_different_keys_produce_different_signatures(self) -> None:
        first = sign_manifest(self.payload, self.key)
        second = sign_manifest(self.payload, self.other_key)
        self.assertNotEqual(first, second)

    def test_unicode_payload_round_trip(self) -> None:
        payload = {"name": "插件", "description": "中文描述"}
        signature = sign_manifest(payload, self.key)
        self.assertTrue(verify_signature(payload, signature, self.key))


class KeyRotationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.old_key = b"old-old-old-old!"
        self.current_key = b"current-key-12345"
        self.unknown_key = b"unknown-key-12345"
        self.payload = {"name": "rotating-plugin", "version": "2.0.0"}

    def test_verify_with_keys_accepts_current_key(self) -> None:
        signature = sign_manifest(self.payload, self.current_key)
        self.assertTrue(
            verify_with_keys(
                self.payload,
                signature,
                [self.old_key, self.current_key],
            )
        )

    def test_verify_with_keys_accepts_old_key_during_rotation(self) -> None:
        signature = sign_manifest(self.payload, self.old_key)
        self.assertTrue(
            verify_with_keys(
                self.payload,
                signature,
                [self.old_key, self.current_key],
            )
        )

    def test_verify_with_keys_rejects_unknown_key(self) -> None:
        signature = sign_manifest(self.payload, self.unknown_key)
        self.assertFalse(
            verify_with_keys(
                self.payload,
                signature,
                [self.old_key, self.current_key],
            )
        )

    def test_verify_with_keys_detects_tampering(self) -> None:
        signature = sign_manifest(self.payload, self.current_key)
        tampered = dict(self.payload)
        tampered["version"] = "2.0.1"
        self.assertFalse(
            verify_with_keys(tampered, signature, [self.old_key, self.current_key])
        )

    def test_verify_with_keys_rejects_empty_key_list(self) -> None:
        signature = sign_manifest(self.payload, self.current_key)
        with self.assertRaisesRegex(SigningError, "at least one signing key"):
            verify_with_keys(self.payload, signature, [])

    def test_verify_with_keys_validates_every_key_before_verification(self) -> None:
        signature = sign_manifest(self.payload, self.current_key)
        with self.assertRaisesRegex(SigningError, "keys\\[1\\] must be at least"):
            verify_with_keys(self.payload, signature, [self.current_key, b"short"])

    def test_verify_with_keys_rejects_non_sequence_keys(self) -> None:
        signature = sign_manifest(self.payload, self.current_key)
        with self.assertRaisesRegex(SigningError, "iterable of signing keys"):
            verify_with_keys(self.payload, signature, self.current_key)  # type: ignore[arg-type]

    def test_verify_with_keys_rejects_malformed_signature(self) -> None:
        with self.assertRaisesRegex(SigningError, "Unsupported signature version"):
            verify_with_keys(
                self.payload,
                f"v9:{'a' * 64}",
                [self.old_key, self.current_key],
            )

    def test_verify_with_keys_preserves_false_for_wrong_key_not_exception(self) -> None:
        signature = sign_manifest(self.payload, self.unknown_key)
        self.assertFalse(
            verify_with_keys(self.payload, signature, [self.current_key])
        )

    def test_verification_errors_are_value_errors(self) -> None:
        self.assertTrue(issubclass(SigningError, ValueError))


if __name__ == "__main__":
    unittest.main()
