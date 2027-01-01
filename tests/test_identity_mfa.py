"""Standard-library tests for RFC 6238 TOTP, drift, replay, and backup codes."""

from __future__ import annotations

import base64
import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

from flowforge.identity.errors import (
    IdentityValidationError,
    InvalidBackupCodeError,
    InvalidMfaCodeError,
    InvalidMfaSecretError,
    MfaAlreadyEnabledError,
    MfaNotEnabledError,
    StateImportError,
)
from flowforge.identity.mfa import (
    BACKUP_CODE_ALPHABET,
    MfaEnrollment,
    MfaManager,
    MfaSetup,
    build_provisioning_uri,
    decode_totp_secret,
    generate_backup_codes,
    generate_totp_secret,
    hash_backup_code,
    hotp,
    normalize_backup_code,
    totp_code,
    totp_counter,
)

UTC = timezone.utc
T0 = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
SHA1_SECRET = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
SHA256_SECRET = base64.b32encode(b"12345678901234567890123456789012").decode().rstrip("=")
SHA512_SECRET = base64.b32encode(
    b"1234567890123456789012345678901234567890123456789012345678901234"
).decode().rstrip("=")


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now = self.now + timedelta(**kwargs)


def fixed_codes(*codes: str):
    return lambda count, length: list(codes)


def make_manager(clock: Clock | None = None, **kwargs: object) -> MfaManager:
    values: dict[str, object] = {
        "clock": clock or Clock(),
        "secret_factory": lambda: SHA1_SECRET,
        "backup_codes_factory": fixed_codes("AAAA", "BBBB", "CCCC"),
    }
    values.update(kwargs)
    return MfaManager(**values)  # type: ignore[arg-type]


class TotpVectorTests(unittest.TestCase):
    def test_rfc4226_hotp_vectors(self) -> None:
        expected = [
            "755224",
            "287082",
            "359152",
            "969429",
            "338314",
            "254676",
            "287922",
            "162583",
            "399871",
            "520489",
        ]
        key = b"12345678901234567890"
        for counter, value in enumerate(expected):
            with self.subTest(counter=counter):
                self.assertEqual(hotp(key, counter), value)
                self.assertEqual(hotp(SHA1_SECRET, counter), value)

    def test_rfc6238_sha1_vectors(self) -> None:
        vectors = {
            59: "94287082",
            1111111109: "07081804",
            1111111111: "14050471",
            1234567890: "89005924",
            2000000000: "69279037",
            20000000000: "65353130",
        }
        for timestamp, expected in vectors.items():
            with self.subTest(timestamp=timestamp):
                self.assertEqual(totp_code(SHA1_SECRET, timestamp, digits=8), expected)

    def test_rfc6238_sha256_vectors(self) -> None:
        vectors = {
            59: "46119246",
            1111111109: "68084774",
            1111111111: "67062674",
            1234567890: "91819424",
            2000000000: "90698825",
            20000000000: "77737706",
        }
        for timestamp, expected in vectors.items():
            with self.subTest(timestamp=timestamp):
                self.assertEqual(
                    totp_code(SHA256_SECRET, timestamp, digits=8, algorithm="sha256"),
                    expected,
                )

    def test_rfc6238_sha512_vectors(self) -> None:
        vectors = {
            59: "90693936",
            1111111109: "25091201",
            1111111111: "99943326",
            1234567890: "93441116",
            2000000000: "38618901",
            20000000000: "47863826",
        }
        for timestamp, expected in vectors.items():
            with self.subTest(timestamp=timestamp):
                self.assertEqual(
                    totp_code(SHA512_SECRET, timestamp, digits=8, algorithm="sha512"),
                    expected,
                )

    def test_generate_totp_secret_and_injectable_randomness(self) -> None:
        secret = generate_totp_secret(20, random_bytes=lambda size: bytes(range(size)))
        self.assertEqual(decode_totp_secret(secret), bytes(range(20)))
        self.assertEqual(len(secret), 32)
        self.assertEqual(len(decode_totp_secret(generate_totp_secret(16))), 16)
        self.assertNotEqual(generate_totp_secret(), generate_totp_secret())
        for byte_length in (9, True, 20.0):
            with self.subTest(byte_length=byte_length):
                with self.assertRaises(IdentityValidationError):
                    generate_totp_secret(byte_length)  # type: ignore[arg-type]
        with self.assertRaises(IdentityValidationError):
            generate_totp_secret(20, random_bytes=123)  # type: ignore[arg-type]
        with self.assertRaises(IdentityValidationError):
            generate_totp_secret(20, random_bytes=lambda size: b"short")

    def test_decode_totp_secret_handles_formatting_and_rejects_bad_input(self) -> None:
        raw = bytes(range(20))
        encoded = base64.b32encode(raw).decode().rstrip("=")
        formatted = " ".join(encoded[i : i + 4] for i in range(0, len(encoded), 4)).lower()
        self.assertEqual(decode_totp_secret(formatted), raw)
        padded = base64.b32encode(bytes(range(16))).decode()
        self.assertEqual(decode_totp_secret(padded), bytes(range(16)))
        self.assertEqual(decode_totp_secret(encoded[:4] + "-" + encoded[4:]), raw)
        for value in ("", "!!!", "A", None, 123):
            with self.subTest(value=value):
                with self.assertRaises(InvalidMfaSecretError):
                    decode_totp_secret(value)  # type: ignore[arg-type]

    def test_hotp_validation(self) -> None:
        for counter in (-1, True, 2**64):
            with self.subTest(counter=counter):
                with self.assertRaises(IdentityValidationError):
                    hotp(SHA1_SECRET, counter)  # type: ignore[arg-type]
        for digits in (5, 11):
            with self.assertRaises(IdentityValidationError):
                hotp(SHA1_SECRET, 0, digits=digits)
        with self.assertRaises(IdentityValidationError):
            hotp(SHA1_SECRET, 0, algorithm="md5")
        with self.assertRaises(InvalidMfaSecretError):
            hotp("!!!", 0)
        with self.assertRaises(InvalidMfaSecretError):
            hotp(b"", 0)

    def test_totp_counter_and_time_inputs(self) -> None:
        self.assertEqual(totp_counter(59, 30), 1)
        self.assertEqual(totp_counter(30, 30), 1)
        self.assertEqual(totp_counter(29, 30), 0)
        self.assertEqual(totp_counter(T0, 30), int(T0.timestamp() // 30))
        self.assertEqual(totp_counter(T0.replace(tzinfo=None), 30), int(T0.timestamp() // 30))
        self.assertEqual(totp_counter(float(T0.timestamp()), 30), int(T0.timestamp() // 30))
        self.assertGreater(totp_counter(None, 30), 0)
        for at in (-1, -0.5):
            with self.assertRaises(IdentityValidationError):
                totp_counter(at)
        for at in (True, "now", object()):
            with self.assertRaises(IdentityValidationError):
                totp_counter(at)  # type: ignore[arg-type]
        for period in (0, -1, True, 1.5):
            with self.assertRaises(IdentityValidationError):
                totp_counter(59, period)  # type: ignore[arg-type]

    def test_totp_code_equivalent_inputs_and_parameters(self) -> None:
        self.assertEqual(totp_code(SHA1_SECRET, T0), totp_code(SHA1_SECRET, int(T0.timestamp())))
        self.assertEqual(totp_code(SHA1_SECRET, T0), totp_code(SHA1_SECRET, T0.timestamp()))
        self.assertEqual(len(totp_code(SHA1_SECRET, T0, digits=8)), 8)
        self.assertRegex(totp_code(SHA1_SECRET), r"^\d{6}$")
        period_code = totp_code(SHA1_SECRET, 59, period=60)
        self.assertEqual(period_code, totp_code(SHA1_SECRET, 0, period=60))
        self.assertNotEqual(period_code, totp_code(SHA1_SECRET, 60, period=60))
        self.assertNotEqual(
            totp_code(SHA1_SECRET, T0),
            totp_code(SHA1_SECRET, T0, algorithm="sha256"),
        )


class ProvisioningAndBackupPrimitiveTests(unittest.TestCase):
    def test_build_provisioning_uri(self) -> None:
        uri = build_provisioning_uri(SHA1_SECRET, "alice@example.com")
        parsed = urlparse(uri)
        self.assertEqual(parsed.scheme, "otpauth")
        self.assertEqual(parsed.netloc, "totp")
        self.assertEqual(unquote(parsed.path), "/FlowForge:alice@example.com")
        query = parse_qs(parsed.query)
        self.assertEqual(query["secret"], [SHA1_SECRET])
        self.assertEqual(query["issuer"], ["FlowForge"])
        self.assertEqual(query["algorithm"], ["SHA1"])
        self.assertEqual(query["digits"], ["6"])
        self.assertEqual(query["period"], ["30"])

    def test_build_provisioning_uri_custom_parameters(self) -> None:
        uri = build_provisioning_uri(
            SHA256_SECRET.lower(),
            "alice",
            issuer="Acme Corp",
            digits=8,
            period=60,
            algorithm="sha256",
        )
        query = parse_qs(urlparse(uri).query)
        self.assertEqual(unquote(urlparse(uri).path), "/Acme Corp:alice")
        self.assertEqual(query["algorithm"], ["SHA256"])
        self.assertEqual(query["digits"], ["8"])
        self.assertEqual(query["period"], ["60"])
        self.assertEqual(query["issuer"], ["Acme Corp"])

    def test_build_provisioning_uri_validation(self) -> None:
        with self.assertRaises(InvalidMfaSecretError):
            build_provisioning_uri("!!!", "alice")
        for kwargs in (
            {"account_name": ""},
            {"account_name": "alice", "issuer": " "},
            {"account_name": "alice", "digits": 5},
            {"account_name": "alice", "period": 0},
            {"account_name": "alice", "algorithm": "md5"},
        ):
            with self.subTest(kwargs=kwargs):
                account = kwargs.pop("account_name", "alice")
                with self.assertRaises(IdentityValidationError):
                    build_provisioning_uri(SHA1_SECRET, account, **kwargs)

    def test_normalize_backup_code(self) -> None:
        self.assertEqual(normalize_backup_code(" ab-cd ef "), "ABCDEF")
        self.assertEqual(normalize_backup_code("aBcD2345"), "ABCD2345")
        for value in ("", "   ", "AB0C", "ABIC", "AB!C", None, 123):
            with self.subTest(value=value):
                with self.assertRaises(IdentityValidationError):
                    normalize_backup_code(value)  # type: ignore[arg-type]

    def test_hash_backup_code(self) -> None:
        expected = hashlib.sha256(b"ABCDEFGHJK").hexdigest()
        self.assertEqual(hash_backup_code("abcdefghjk"), expected)
        self.assertEqual(hash_backup_code("abcd-efgh jk"), expected)
        with self.assertRaises(IdentityValidationError):
            hash_backup_code("invalid-0")

    def test_generate_backup_codes(self) -> None:
        raw = bytes(range(20))
        codes = generate_backup_codes(2, 10, random_bytes=lambda size: raw[:size])
        self.assertEqual(len(codes), 2)
        self.assertTrue(all(len(code) == 10 for code in codes))
        self.assertTrue(all(set(code) <= set(BACKUP_CODE_ALPHABET) for code in codes))
        self.assertEqual(len(set(codes)), 2)
        default_codes = generate_backup_codes()
        self.assertEqual(len(default_codes), 10)
        self.assertEqual(len(set(default_codes)), 10)
        with self.assertRaises(IdentityValidationError):
            generate_backup_codes(2, 10, random_bytes=lambda size: b"\x00" * size)
        for count, length in ((0, 10), (101, 10), (10, 3), (10, 65), (True, 10)):
            with self.subTest(count=count, length=length):
                with self.assertRaises(IdentityValidationError):
                    generate_backup_codes(count, length)  # type: ignore[arg-type]
        with self.assertRaises(IdentityValidationError):
            generate_backup_codes(2, 10, random_bytes=123)  # type: ignore[arg-type]
        with self.assertRaises(IdentityValidationError):
            generate_backup_codes(2, 10, random_bytes=lambda size: b"short")

    def test_backup_codes_hashed_in_storage_and_export(self) -> None:
        manager = make_manager()
        setup = manager.enroll("user-1")
        self.assertIsInstance(setup, MfaSetup)
        self.assertEqual(setup.backup_codes, ("AAAA", "BBBB", "CCCC"))
        self.assertTrue(all(len(h) == 64 for h in setup.enrollment.backup_code_hashes))
        self.assertNotIn("AAAA", repr(setup))
        state = json.dumps(manager.export_state())
        self.assertNotIn("AAAA", state)
        self.assertIn(hash_backup_code("AAAA"), state)

    def test_mfa_enrollment_validation_and_round_trip(self) -> None:
        with self.assertRaises(InvalidMfaSecretError):
            MfaEnrollment("user-1", "!!!")
        with self.assertRaises(IdentityValidationError):
            MfaEnrollment("user-1", SHA1_SECRET, backup_code_hashes=("raw",))
        with self.assertRaises(IdentityValidationError):
            MfaEnrollment("user-1", SHA1_SECRET, backup_code_hashes=("a" * 64, "a" * 64))
        with self.assertRaises(IdentityValidationError):
            MfaEnrollment("user-1", SHA1_SECRET, last_accepted_counter=-1)
        with self.assertRaises(IdentityValidationError):
            MfaEnrollment("user-1", SHA1_SECRET, enabled="yes")  # type: ignore[arg-type]
        enrollment = MfaEnrollment(
            "user-1",
            SHA1_SECRET,
            enabled=True,
            created_at=T0.replace(tzinfo=None),
            last_accepted_counter=5,
            backup_code_hashes=(hash_backup_code("AAAA"),),
        )
        self.assertEqual(enrollment.created_at, T0)
        self.assertEqual(MfaEnrollment.from_dict(enrollment.to_dict()), enrollment)

    def test_manager_configuration_validation(self) -> None:
        invalid = (
            {"clock": 123},
            {"issuer": " "},
            {"period": 0},
            {"digits": 5},
            {"digits": 11},
            {"algorithm": "md5"},
            {"drift_windows": -1},
            {"backup_code_count": 0},
            {"backup_code_count": 101},
            {"backup_code_length": 3},
            {"backup_code_length": 65},
            {"secret_factory": 1},
            {"backup_codes_factory": 1},
        )
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(IdentityValidationError):
                    MfaManager(**kwargs)  # type: ignore[arg-type]


class MfaEnrollmentFlowTests(unittest.TestCase):
    def test_enroll_returns_setup_and_pending_enrollment(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        setup = manager.enroll("user-1", account_name="alice@example.com")
        self.assertFalse(setup.enrollment.enabled)
        self.assertFalse(manager.has_enabled("user-1"))
        self.assertIsNotNone(manager.get_enrollment("user-1"))
        self.assertTrue(setup.provisioning_uri.startswith("otpauth://totp/"))
        self.assertEqual(setup.provisioning_uri, manager.provisioning_uri("user-1", account_name="alice@example.com"))
        self.assertEqual(len(setup.enrollment.backup_code_hashes), 3)

    def test_enroll_replaces_pending_but_rejects_enabled(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        first = manager.enroll("user-1")
        second = manager.enroll("user-1")
        self.assertEqual(first.enrollment.created_at, second.enrollment.created_at)
        code = totp_code(second.enrollment.secret, clock.now)
        manager.confirm_enrollment("user-1", code)
        with self.assertRaises(MfaAlreadyEnabledError):
            manager.enroll("user-1")

    def test_confirm_enrollment(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        with self.assertRaises(MfaNotEnabledError):
            manager.confirm_enrollment("missing", "123456")
        setup = manager.enroll("user-1")
        code = totp_code(setup.enrollment.secret, clock.now)
        confirmed = manager.confirm_enrollment("user-1", code)
        self.assertTrue(confirmed.enabled)
        self.assertEqual(confirmed.last_accepted_counter, totp_counter(clock.now))
        with self.assertRaises(MfaAlreadyEnabledError):
            manager.confirm_enrollment("user-1", code)

    def test_confirm_enrollment_rejects_bad_code(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        manager.enroll("user-1")
        with self.assertRaises(InvalidMfaCodeError):
            manager.confirm_enrollment("user-1", "000000")

    def test_verify_code_and_replay_protection(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        setup = manager.enroll("user-1")
        code = totp_code(setup.enrollment.secret, clock.now)
        manager.confirm_enrollment("user-1", code)
        with self.assertRaises(InvalidMfaCodeError) as ctx:
            manager.verify_code("user-1", code)
        self.assertEqual(ctx.exception.reason, "replayed")
        clock.advance(seconds=30)
        new_code = totp_code(setup.enrollment.secret, clock.now)
        self.assertEqual(manager.verify_code("user-1", new_code), totp_counter(clock.now))
        clock.advance(seconds=30)
        with self.assertRaises(InvalidMfaCodeError) as ctx:
            manager.verify_code("user-1", new_code)
        self.assertEqual(ctx.exception.reason, "replayed")

    def test_drift_window_accepts_previous_and_next_codes(self) -> None:
        clock = Clock()
        manager = make_manager(clock, drift_windows=1)
        setup = manager.enroll("user-1")
        previous = totp_code(setup.enrollment.secret, clock.now - timedelta(seconds=30))
        manager.confirm_enrollment("user-1", previous)
        current = totp_code(setup.enrollment.secret, clock.now)
        self.assertEqual(manager.verify_code("user-1", current), totp_counter(clock.now))
        nxt = totp_code(setup.enrollment.secret, clock.now + timedelta(seconds=30))
        self.assertEqual(manager.verify_code("user-1", nxt), totp_counter(clock.now) + 1)

    def test_zero_drift_rejects_adjacent_codes(self) -> None:
        clock = Clock()
        manager = make_manager(clock, drift_windows=0)
        setup = manager.enroll("user-1")
        manager.confirm_enrollment("user-1", totp_code(setup.enrollment.secret, clock.now))
        with self.assertRaises(InvalidMfaCodeError):
            manager.verify_code("user-1", totp_code(setup.enrollment.secret, clock.now - timedelta(seconds=30)))
        with self.assertRaises(InvalidMfaCodeError):
            manager.verify_code("user-1", totp_code(setup.enrollment.secret, clock.now + timedelta(seconds=30)))

    def test_future_code_cannot_be_replayed_later(self) -> None:
        clock = Clock()
        manager = make_manager(clock, drift_windows=1)
        setup = manager.enroll("user-1")
        current = totp_code(setup.enrollment.secret, clock.now)
        manager.confirm_enrollment("user-1", current)
        future = totp_code(setup.enrollment.secret, clock.now + timedelta(seconds=30))
        self.assertEqual(manager.verify_code("user-1", future), totp_counter(clock.now) + 1)
        clock.advance(seconds=30)
        with self.assertRaises(InvalidMfaCodeError) as ctx:
            manager.verify_code("user-1", future)
        self.assertEqual(ctx.exception.reason, "replayed")
        later = totp_code(setup.enrollment.secret, clock.now + timedelta(seconds=30))
        self.assertTrue(manager.verify("user-1", later))

    def test_verify_code_error_reasons(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        with self.assertRaises(MfaNotEnabledError):
            manager.verify_code("missing", "123456")
        setup = manager.enroll("user-1")
        with self.assertRaises(MfaNotEnabledError):
            manager.verify_code("user-1", totp_code(setup.enrollment.secret, clock.now))
        manager.confirm_enrollment("user-1", totp_code(setup.enrollment.secret, clock.now))
        for bad in (None, 123, "12345", "abcdef", "000000"):
            with self.subTest(bad=bad):
                with self.assertRaises(InvalidMfaCodeError) as ctx:
                    manager.verify_code("user-1", bad)  # type: ignore[arg-type]
                self.assertIn(ctx.exception.reason, ("malformed", "invalid_code"))

    def test_verify_boolean_wrapper(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        setup = manager.enroll("user-1")
        code = totp_code(setup.enrollment.secret, clock.now)
        manager.confirm_enrollment("user-1", code)
        self.assertFalse(manager.verify("user-1", code))
        clock.advance(seconds=30)
        self.assertTrue(manager.verify("user-1", totp_code(setup.enrollment.secret, clock.now)))
        self.assertFalse(manager.verify("missing", "123456"))

    def test_custom_digits_and_period(self) -> None:
        clock = Clock()
        manager = make_manager(clock, digits=8, period=60)
        setup = manager.enroll("user-1")
        code = totp_code(setup.enrollment.secret, clock.now, digits=8, period=60)
        self.assertEqual(len(code), 8)
        manager.confirm_enrollment("user-1", code)
        clock.advance(seconds=60)
        self.assertTrue(manager.verify("user-1", totp_code(setup.enrollment.secret, clock.now, digits=8, period=60)))


class BackupCodeFlowTests(unittest.TestCase):
    def test_backup_code_single_use(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        setup = manager.enroll("user-1")
        manager.confirm_enrollment("user-1", totp_code(setup.enrollment.secret, clock.now))
        self.assertTrue(manager.verify_backup_code("user-1", "aaaa"))
        with self.assertRaises(InvalidBackupCodeError) as ctx:
            manager.verify_backup_code("user-1", "AAAA")
        self.assertEqual(ctx.exception.reason, "invalid_or_used")
        self.assertTrue(manager.verify_backup_code("user-1", "b-b-b-b"))
        enrollment = manager.get_enrollment("user-1")
        assert enrollment is not None
        self.assertEqual(len(enrollment.backup_code_hashes), 1)

    def test_backup_code_malformed_and_not_enabled(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        with self.assertRaises(MfaNotEnabledError):
            manager.verify_backup_code("missing", "AAAA")
        setup = manager.enroll("user-1")
        with self.assertRaises(MfaNotEnabledError):
            manager.verify_backup_code("user-1", "AAAA")
        manager.confirm_enrollment("user-1", totp_code(setup.enrollment.secret, clock.now))
        for bad in ("", "0000", "AB!C", None):
            with self.subTest(bad=bad):
                with self.assertRaises(InvalidBackupCodeError) as ctx:
                    manager.verify_backup_code("user-1", bad)  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.reason, "malformed")
        with self.assertRaises(InvalidBackupCodeError) as ctx:
            manager.verify_backup_code("user-1", "ZZZZ")
        self.assertEqual(ctx.exception.reason, "invalid_or_used")

    def test_regenerate_backup_codes(self) -> None:
        clock = Clock()
        rounds = iter([["AAAA", "BBBB"], ["CCCC", "DDDD"]])
        manager = make_manager(
            clock,
            backup_code_count=2,
            backup_codes_factory=lambda count, length: next(rounds),
        )
        setup = manager.enroll("user-1")
        manager.confirm_enrollment("user-1", totp_code(setup.enrollment.secret, clock.now))
        regenerated = manager.regenerate_backup_codes("user-1")
        self.assertEqual(regenerated, ("CCCC", "DDDD"))
        with self.assertRaises(InvalidBackupCodeError):
            manager.verify_backup_code("user-1", "AAAA")
        self.assertTrue(manager.verify_backup_code("user-1", "CCCC"))
        with self.assertRaises(MfaNotEnabledError):
            manager.regenerate_backup_codes("missing")

    def test_disable_clears_state_and_allows_reenrollment(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        setup = manager.enroll("user-1")
        manager.confirm_enrollment("user-1", totp_code(setup.enrollment.secret, clock.now))
        disabled = manager.disable("user-1")
        self.assertFalse(disabled.enabled)
        self.assertEqual(disabled.backup_code_hashes, ())
        self.assertIsNone(disabled.last_accepted_counter)
        with self.assertRaises(MfaNotEnabledError):
            manager.verify_code("user-1", totp_code(setup.enrollment.secret, clock.now))
        with self.assertRaises(MfaNotEnabledError):
            manager.verify_backup_code("user-1", "AAAA")
        self.assertFalse(manager.has_enabled("user-1"))
        self.assertFalse(manager.enroll("user-1").enrollment.enabled)
        with self.assertRaises(MfaNotEnabledError):
            manager.disable("missing")

    def test_provisioning_uri_for_existing_enrollment(self) -> None:
        manager = make_manager()
        with self.assertRaises(MfaNotEnabledError):
            manager.provisioning_uri("missing")
        manager.enroll("user-1", account_name="alice@example.com")
        uri = manager.provisioning_uri("user-1")
        self.assertEqual(
            uri,
            build_provisioning_uri(SHA1_SECRET, "user-1"),
        )


class MfaStateTests(unittest.TestCase):
    def test_export_import_round_trip(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        setup = manager.enroll("user-1")
        manager.confirm_enrollment("user-1", totp_code(setup.enrollment.secret, clock.now))
        self.assertTrue(manager.verify_backup_code("user-1", "AAAA"))
        exported = manager.export_state()
        restored = MfaManager(clock=clock)
        restored.import_state(json.loads(json.dumps(exported)))
        self.assertEqual(restored.export_state(), exported)
        self.assertTrue(restored.has_enabled("user-1"))
        clock.advance(seconds=30)
        self.assertTrue(restored.verify("user-1", totp_code(setup.enrollment.secret, clock.now)))
        self.assertTrue(restored.verify_backup_code("user-1", "BBBB"))
        with self.assertRaises(InvalidBackupCodeError):
            restored.verify_backup_code("user-1", "AAAA")

    def test_import_state_rejects_corruption_atomically(self) -> None:
        clock = Clock()
        manager = make_manager(clock)
        setup = manager.enroll("user-1")
        manager.confirm_enrollment("user-1", totp_code(setup.enrollment.secret, clock.now))
        before = manager.export_state()
        item = manager.get_enrollment("user-1").to_dict()  # type: ignore[union-attr]
        corruptions = (
            {"enrollments": "not-a-list"},
            {},
            {"enrollments": [item, item]},
            {"enrollments": [dict(item, secret="!!!")]},
            {"enrollments": [dict(item, backup_code_hashes=["raw"])]},
            {"enrollments": [dict(item, created_at="bad")]},
        )
        for state in corruptions:
            with self.subTest(state=state):
                with self.assertRaises(StateImportError):
                    manager.import_state(state)
                self.assertEqual(manager.export_state(), before)

    def test_replace_all_rejects_duplicates_and_non_enrollments(self) -> None:
        manager = make_manager()
        setup = manager.enroll("user-1")
        with self.assertRaises(StateImportError):
            manager.replace_all([setup.enrollment, setup.enrollment])
        with self.assertRaises(StateImportError):
            manager.replace_all([setup.enrollment, "not-an-enrollment"])  # type: ignore[list-item]


if __name__ == "__main__":
    unittest.main()
