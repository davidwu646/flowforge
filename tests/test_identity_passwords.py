"""Standard-library tests for PBKDF2 hashing, history, and strength scoring."""

from __future__ import annotations

import base64
import hashlib
import math
import unittest
from dataclasses import FrozenInstanceError

from flowforge.identity.errors import IdentityValidationError
from flowforge.identity.passwords import (
    COMMON_PASSWORDS,
    DEFAULT_DIGEST_BYTES,
    DEFAULT_ITERATIONS,
    DEFAULT_SALT_BYTES,
    HASH_ALGORITHM,
    ParsedPasswordHash,
    PasswordHasher,
    StrengthResult,
    estimate_entropy,
    is_password_reused,
    score_password,
    update_password_history,
)

ITERATIONS = 1000


def make_hasher(**kwargs: object) -> PasswordHasher:
    values: dict[str, object] = {"iterations": ITERATIONS}
    values.update(kwargs)
    return PasswordHasher(**values)  # type: ignore[arg-type]


def tamper(encoded: str, index: int) -> str:
    parts = encoded.split("$")
    raw = bytearray(base64.b64decode(parts[index]))
    raw[0] ^= 0x01
    parts[index] = base64.b64encode(bytes(raw)).decode("ascii")
    return "$".join(parts)


class PasswordHashingTests(unittest.TestCase):
    def test_encoded_format_contains_all_components(self) -> None:
        hasher = make_hasher()
        encoded = hasher.hash("CorrectHorse1!")
        parts = encoded.split("$")
        self.assertEqual(len(parts), 4)
        self.assertEqual(parts[0], HASH_ALGORITHM)
        self.assertEqual(int(parts[1]), ITERATIONS)
        self.assertGreater(len(base64.b64decode(parts[2])), 0)
        self.assertEqual(len(base64.b64decode(parts[3])), DEFAULT_DIGEST_BYTES)

    def test_same_password_gets_unique_salts(self) -> None:
        hasher = make_hasher()
        first = hasher.hash("CorrectHorse1!")
        second = hasher.hash("CorrectHorse1!")
        self.assertNotEqual(first, second)
        self.assertNotEqual(hasher.parse(first).salt, hasher.parse(second).salt)

    def test_explicit_salt_is_deterministic(self) -> None:
        hasher = make_hasher()
        first = hasher.hash("CorrectHorse1!", salt=b"fixed-salt-12345")
        second = hasher.hash("CorrectHorse1!", salt=b"fixed-salt-12345")
        self.assertEqual(first, second)

    def test_hash_rejects_invalid_inputs_and_configuration(self) -> None:
        with self.assertRaises(IdentityValidationError):
            make_hasher().hash(123)  # type: ignore[arg-type]
        with self.assertRaises(IdentityValidationError):
            make_hasher().hash("x", salt=b"")
        with self.assertRaises(IdentityValidationError):
            make_hasher().hash("x", salt="salt")  # type: ignore[arg-type]
        for kwargs in (
            {"iterations": 0},
            {"iterations": True},
            {"salt_bytes": 0},
            {"digest_bytes": 8},
            {"algorithm": "md5"},
            {"salt_factory": "not-callable"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(IdentityValidationError):
                    PasswordHasher(**kwargs)  # type: ignore[arg-type]
        with self.assertRaises(IdentityValidationError):
            make_hasher(salt_factory=lambda: b"").hash("x")
        short_salt_hash = make_hasher(salt_factory=lambda: b"ok").hash("x")
        self.assertTrue(make_hasher().needs_rehash(short_salt_hash))

    def test_verify_round_trip_and_wrong_password(self) -> None:
        hasher = make_hasher()
        encoded = hasher.hash("CorrectHorse1!")
        self.assertTrue(hasher.verify("CorrectHorse1!", encoded))
        self.assertFalse(hasher.verify("CorrectHorse2!", encoded))
        self.assertFalse(hasher.verify("", encoded))
        self.assertFalse(hasher.verify(None, encoded))  # type: ignore[arg-type]
        self.assertFalse(hasher.verify("CorrectHorse1!", None))  # type: ignore[arg-type]

    def test_verify_rejects_tampered_digest(self) -> None:
        hasher = make_hasher()
        encoded = hasher.hash("CorrectHorse1!")
        self.assertFalse(hasher.verify("CorrectHorse1!", tamper(encoded, 3)))

    def test_verify_rejects_tampered_salt(self) -> None:
        hasher = make_hasher()
        encoded = hasher.hash("CorrectHorse1!")
        self.assertFalse(hasher.verify("CorrectHorse1!", tamper(encoded, 2)))

    def test_verify_rejects_tampered_iterations(self) -> None:
        hasher = make_hasher()
        encoded = hasher.hash("CorrectHorse1!")
        parts = encoded.split("$")
        parts[1] = str(ITERATIONS + 1)
        self.assertFalse(hasher.verify("CorrectHorse1!", "$".join(parts)))

    def test_verify_rejects_malformed_encodings(self) -> None:
        hasher = make_hasher()
        malformed = (
            "",
            "not-a-hash",
            "a$b$c",
            "pbkdf2_sha256$notint$c2FsdA==$ZGlnZXN0",
            "pbkdf2_sha256$0$c2FsdA==$ZGlnZXN0",
            "md5$1000$c2FsdA==$ZGlnZXN0",
            "pbkdf2_sha256$1000$***$ZGlnZXN0",
            "pbkdf2_sha256$1000$c2FsdA==$***",
            "pbkdf2_sha256$1000$$ZGlnZXN0",
            "pbkdf2_sha256$1000$c2FsdA==$AA==",
            "pbkdf2_sha256$999999999$c2FsdA==$ZGlnZXN0",
        )
        for encoded in malformed:
            with self.subTest(encoded=encoded):
                self.assertFalse(hasher.verify("CorrectHorse1!", encoded))

    def test_parse_returns_components(self) -> None:
        hasher = make_hasher()
        encoded = hasher.hash("CorrectHorse1!", salt=b"fixed-salt-12345")
        parsed = hasher.parse(encoded)
        self.assertIsInstance(parsed, ParsedPasswordHash)
        self.assertEqual(parsed.algorithm, HASH_ALGORITHM)
        self.assertEqual(parsed.iterations, ITERATIONS)
        self.assertEqual(parsed.salt, b"fixed-salt-12345")
        self.assertEqual(len(parsed.digest), DEFAULT_DIGEST_BYTES)

    def test_needs_rehash_on_iteration_changes(self) -> None:
        hasher = make_hasher(iterations=ITERATIONS)
        encoded = hasher.hash("CorrectHorse1!")
        self.assertFalse(hasher.needs_rehash(encoded))
        self.assertTrue(hasher.needs_rehash(encoded, target_iterations=ITERATIONS + 1))
        self.assertFalse(hasher.needs_rehash(encoded, target_iterations=ITERATIONS - 1))
        stronger = make_hasher(iterations=ITERATIONS + 1)
        self.assertTrue(stronger.needs_rehash(encoded))

    def test_needs_rehash_returns_true_for_malformed(self) -> None:
        hasher = make_hasher()
        for encoded in ("", "bad", "pbkdf2_sha256$1$bad$bad"):
            with self.subTest(encoded=encoded):
                self.assertTrue(hasher.needs_rehash(encoded))

    def test_needs_rehash_detects_algorithm_and_component_sizes(self) -> None:
        hasher = make_hasher(salt_bytes=DEFAULT_SALT_BYTES, digest_bytes=DEFAULT_DIGEST_BYTES)
        encoded = hasher.hash("CorrectHorse1!")
        parts = encoded.split("$")
        parts[0] = "pbkdf2_sha512"
        self.assertTrue(hasher.needs_rehash("$".join(parts)))
        short_salt = hasher.hash("CorrectHorse1!", salt=b"short")
        self.assertTrue(hasher.needs_rehash(short_salt))
        with self.assertRaises(IdentityValidationError):
            hasher.needs_rehash(encoded, target_iterations=0)
        with self.assertRaises(IdentityValidationError):
            hasher.needs_rehash(encoded, target_iterations=True)  # type: ignore[arg-type]

    def test_verify_dummy_performs_verification(self) -> None:
        hasher = make_hasher()
        self.assertIsNone(hasher.verify_dummy("anything"))
        self.assertIsNone(hasher.verify_dummy("anything-else"))

    def test_defaults_and_constants(self) -> None:
        self.assertEqual(DEFAULT_ITERATIONS, 600_000)
        self.assertEqual(DEFAULT_SALT_BYTES, 16)
        self.assertEqual(DEFAULT_DIGEST_BYTES, 32)
        self.assertEqual(HASH_ALGORITHM, "pbkdf2_sha256")
        self.assertGreaterEqual(len(COMMON_PASSWORDS), 20)
        self.assertIn("password", COMMON_PASSWORDS)

    def test_custom_salt_factory_is_injectable(self) -> None:
        hasher = make_hasher(salt_factory=lambda: b"0123456789abcdef")
        encoded = hasher.hash("CorrectHorse1!")
        self.assertEqual(hasher.parse(encoded).salt, b"0123456789abcdef")
        self.assertTrue(hasher.verify("CorrectHorse1!", encoded))
        self.assertFalse(hasher.needs_rehash(encoded))

    def test_hash_created_by_weaker_hasher_verifies_under_stronger(self) -> None:
        weak = make_hasher(iterations=ITERATIONS)
        strong = make_hasher(iterations=ITERATIONS + 500)
        encoded = weak.hash("CorrectHorse1!")
        self.assertTrue(strong.verify("CorrectHorse1!", encoded))
        self.assertTrue(strong.needs_rehash(encoded))

    def test_hash_matches_direct_pbkdf2(self) -> None:
        hasher = make_hasher(iterations=ITERATIONS, digest_bytes=32)
        salt = b"fixed-salt-12345"
        encoded = hasher.hash("CorrectHorse1!", salt=salt)
        parsed = hasher.parse(encoded)
        expected = hashlib.pbkdf2_hmac(
            "sha256",
            b"CorrectHorse1!",
            salt,
            ITERATIONS,
            dklen=32,
        )
        self.assertEqual(parsed.digest, expected)


class PasswordHistoryTests(unittest.TestCase):
    def test_history_detects_reuse_within_limit(self) -> None:
        hasher = make_hasher()
        first = hasher.hash("FirstPassword1!")
        second = hasher.hash("SecondPassword2!")
        third = hasher.hash("ThirdPassword3!")
        history = (third, second, first)
        self.assertTrue(is_password_reused("FirstPassword1!", history, hasher))
        self.assertTrue(is_password_reused("SecondPassword2!", history, hasher))
        self.assertFalse(is_password_reused("UnusedPassword4!", history, hasher))
        self.assertTrue(is_password_reused("FirstPassword1!", history, hasher, history_size=3))
        self.assertFalse(is_password_reused("FirstPassword1!", history, hasher, history_size=2))

    def test_update_password_history_truncates(self) -> None:
        self.assertEqual(update_password_history(("b", "c"), "a", size=2), ("a", "b"))
        self.assertEqual(update_password_history(("b",), "a", size=5), ("a", "b"))
        self.assertEqual(update_password_history(("b",), "a", size=0), ())
        with self.assertRaises(IdentityValidationError):
            update_password_history((), "a", size=-1)
        with self.assertRaises(IdentityValidationError):
            update_password_history((), "a", size=True)  # type: ignore[arg-type]

    def test_history_ignores_malformed_entries(self) -> None:
        hasher = make_hasher()
        encoded = hasher.hash("CorrectHorse1!")
        self.assertTrue(is_password_reused("CorrectHorse1!", ("malformed", encoded), hasher))


class PasswordStrengthTests(unittest.TestCase):
    def test_common_passwords_score_zero(self) -> None:
        for password in ("password", "123456", "qwerty", "PassWord123", "P@ssw0rd"):
            with self.subTest(password=password):
                result = score_password(password)
                self.assertEqual(result.score, 0)
                self.assertIn("common_password", result.feedback)
                self.assertEqual(result.label, "very_weak")

    def test_empty_and_non_string_strength(self) -> None:
        empty = score_password("")
        self.assertEqual(empty.score, 0)
        self.assertEqual(empty.entropy_bits, 0.0)
        self.assertIn("empty", empty.feedback)
        self.assertIn("too_short", empty.feedback)
        invalid = score_password(None)  # type: ignore[arg-type]
        self.assertEqual(invalid.score, 0)
        self.assertIn("invalid_type", invalid.feedback)

    def test_strong_passwords_score_four(self) -> None:
        for password in ("CorrectHorseBatteryStaple9!", "Xy7$kLm2#Qp9!vRt"):
            with self.subTest(password=password):
                result = score_password(password)
                self.assertEqual(result.score, 4)
                self.assertEqual(result.label, "very_strong")
                self.assertEqual(result.feedback, ())

    def test_medium_password_scores(self) -> None:
        short = score_password("aB3$xY7!")
        self.assertEqual(short.score, 2)
        self.assertIn("add_length", short.feedback)
        longer = score_password("aB3$xY7!mN2q")
        self.assertEqual(longer.score, 3)
        self.assertEqual(longer.label, "strong")
        lower = score_password("lowercaseonly")
        self.assertEqual(lower.score, 3)
        self.assertIn("add_uppercase", lower.feedback)
        self.assertIn("add_digit", lower.feedback)
        self.assertIn("add_symbol", lower.feedback)

    def test_repeated_characters_are_penalized(self) -> None:
        result = score_password("aaaaaaaaaaaa")
        self.assertEqual(result.score, 0)
        self.assertIn("repeated_characters", result.feedback)
        self.assertIn("repeated_pattern", result.feedback)
        self.assertLess(result.entropy_bits, estimate_entropy("aaaaaaaaaaaa"))

    def test_sequential_characters_are_penalized(self) -> None:
        for password in ("abcdefgh", "abcdefghijkl", "1234567890ab", "zyxwvutsrqpo"):
            with self.subTest(password=password):
                result = score_password(password)
                self.assertEqual(result.score, 0)
                self.assertIn("sequential_characters", result.feedback)

    def test_repeated_patterns_are_penalized(self) -> None:
        result = score_password("abcabcabcabc")
        self.assertEqual(result.score, 0)
        self.assertIn("repeated_pattern", result.feedback)
        self.assertLess(result.entropy_bits, estimate_entropy("abcabcabcabc"))

    def test_missing_class_feedback_codes(self) -> None:
        lower = score_password("lower")
        for code in ("add_uppercase", "add_digit", "add_symbol", "add_length", "increase_length"):
            self.assertIn(code, lower.feedback)
        upper_digits = score_password("ABC123!!")
        self.assertIn("add_lowercase", upper_digits.feedback)
        self.assertIn("sequential_characters", upper_digits.feedback)

    def test_strength_result_is_frozen_and_label_maps_scores(self) -> None:
        result = StrengthResult(2, 50.0, ("add_length",))
        with self.assertRaises(FrozenInstanceError):
            result.score = 4  # type: ignore[misc]
        labels = [StrengthResult(score, 0.0, ()).label for score in range(5)]
        self.assertEqual(labels, ["very_weak", "weak", "fair", "strong", "very_strong"])

    def test_entropy_estimate_pool_sizes(self) -> None:
        self.assertEqual(estimate_entropy(""), 0.0)
        self.assertEqual(estimate_entropy(None), 0.0)  # type: ignore[arg-type]
        self.assertAlmostEqual(estimate_entropy("a"), math.log2(26))
        self.assertAlmostEqual(estimate_entropy("A"), math.log2(26))
        self.assertAlmostEqual(estimate_entropy("aA"), 2 * math.log2(52))
        self.assertAlmostEqual(estimate_entropy("aA1!"), 4 * math.log2(95))
        self.assertAlmostEqual(estimate_entropy("a "), 2 * math.log2(27))
        self.assertAlmostEqual(estimate_entropy("aé"), 2 * math.log2(126))

    def test_score_is_always_bounded_zero_to_four(self) -> None:
        samples = ("", "a", "a" * 200, "CorrectHorse1!", "123", "!@#$%^&*()", "ééééééééééééé")
        for sample in samples:
            with self.subTest(sample=sample):
                result = score_password(sample)
                self.assertGreaterEqual(result.score, 0)
                self.assertLessEqual(result.score, 4)
                self.assertGreaterEqual(result.entropy_bits, 0.0)


if __name__ == "__main__":
    unittest.main()
