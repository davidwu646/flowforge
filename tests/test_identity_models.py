"""Standard-library tests for identity models, email normalization, and policy."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge.identity.errors import (
    IdentityValidationError,
    InvalidEmailError,
    WeakPasswordError,
)
from flowforge.identity.models import (
    FingerprintPolicy,
    Invitation,
    InvitationStatus,
    IssuedInvitation,
    LoginAttempt,
    PasswordPolicy,
    PasswordViolation,
    Session,
    User,
    UserStatus,
    coerce_fingerprint_policy,
    coerce_invitation_status,
    coerce_user_status,
    is_sha256_hex,
    normalize_email,
    validate_display_name,
    validate_identifier,
)

UTC = timezone.utc
T0 = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
TOKEN_HASH = "a" * 64


def make_user(**overrides: object) -> User:
    values: dict[str, object] = {
        "id": "user-1",
        "email": "alice@example.com",
        "display_name": "Alice",
        "created_at": T0,
    }
    values.update(overrides)
    return User(**values)  # type: ignore[arg-type]


def make_session(**overrides: object) -> Session:
    values: dict[str, object] = {
        "id": "session-1",
        "user_id": "user-1",
        "created_at": T0,
        "expires_at": T0 + timedelta(hours=1),
        "last_seen_at": T0,
        "absolute_expires_at": T0 + timedelta(hours=2),
    }
    values.update(overrides)
    return Session(**values)  # type: ignore[arg-type]


def make_invitation(**overrides: object) -> Invitation:
    values: dict[str, object] = {
        "id": "inv-1",
        "email": "bob@example.com",
        "tenant_id": "tenant-1",
        "role": "editor",
        "token_hash": TOKEN_HASH,
        "invited_by": "alice",
        "created_at": T0,
        "expires_at": T0 + timedelta(days=7),
    }
    values.update(overrides)
    return Invitation(**values)  # type: ignore[arg-type]


class EmailNormalizationTests(unittest.TestCase):
    def test_lowercases_and_trims(self) -> None:
        self.assertEqual(normalize_email("  Alice@Example.COM  "), "alice@example.com")

    def test_preserves_practical_local_and_domain_punctuation(self) -> None:
        self.assertEqual(
            normalize_email("User.Name+tag@Sub.Example.CO.UK"),
            "user.name+tag@sub.example.co.uk",
        )
        self.assertEqual(normalize_email("a@b.co"), "a@b.co")

    def test_rejects_non_string(self) -> None:
        for value in (None, 123, b"alice@example.com"):
            with self.subTest(value=value):
                with self.assertRaises(InvalidEmailError) as ctx:
                    normalize_email(value)
                self.assertEqual(ctx.exception.reason, "not_string")

    def test_rejects_empty_and_inner_whitespace(self) -> None:
        for value, reason in (("", "empty"), ("   ", "empty"), ("a b@example.com", "whitespace")):
            with self.subTest(value=value):
                with self.assertRaises(InvalidEmailError) as ctx:
                    normalize_email(value)
                self.assertEqual(ctx.exception.reason, reason)

    def test_rejects_control_characters(self) -> None:
        with self.assertRaises(InvalidEmailError) as ctx:
            normalize_email("alice\n@example.com")
        self.assertEqual(ctx.exception.reason, "control_character")

    def test_rejects_missing_or_multiple_at_signs(self) -> None:
        for value in ("alice.example.com", "a@@example.com", "a@b@c.com"):
            with self.subTest(value=value):
                with self.assertRaises(InvalidEmailError) as ctx:
                    normalize_email(value)
                self.assertEqual(ctx.exception.reason, "invalid_format")

    def test_rejects_missing_local_or_domain(self) -> None:
        cases = (("@example.com", "missing_local_part"), ("alice@", "missing_domain"))
        for value, reason in cases:
            with self.subTest(value=value):
                with self.assertRaises(InvalidEmailError) as ctx:
                    normalize_email(value)
                self.assertEqual(ctx.exception.reason, reason)

    def test_rejects_bad_local_parts(self) -> None:
        for value in (".alice@example.com", "alice.@example.com", "al..ice@example.com", "alice<>@example.com"):
            with self.subTest(value=value):
                with self.assertRaises(InvalidEmailError) as ctx:
                    normalize_email(value)
                self.assertEqual(ctx.exception.reason, "invalid_local_part")

    def test_rejects_overlong_local_and_total(self) -> None:
        with self.assertRaises(InvalidEmailError) as ctx:
            normalize_email("a" * 65 + "@example.com")
        self.assertEqual(ctx.exception.reason, "local_part_too_long")
        long_domain = ".".join(["b" * 63, "c" * 63, "d" * 63]) + ".com"
        with self.assertRaises(InvalidEmailError) as ctx:
            normalize_email("a" * 64 + "@" + long_domain)
        self.assertEqual(ctx.exception.reason, "too_long")

    def test_rejects_bad_domains(self) -> None:
        for value in (
            "a@example",
            "a@.example.com",
            "a@example..com",
            "a@example.com.",
            "a@-example.com",
            "a@example-.com",
            "a@exam_ple.com",
            "a@example.c",
        ):
            with self.subTest(value=value):
                with self.assertRaises(InvalidEmailError):
                    normalize_email(value)

    def test_rejects_non_ascii_addresses(self) -> None:
        for value in ("álice@example.com", "a@exämple.com"):
            with self.subTest(value=value):
                with self.assertRaises(InvalidEmailError) as ctx:
                    normalize_email(value)
                self.assertEqual(ctx.exception.reason, "non_ascii")


class ValidationHelperTests(unittest.TestCase):
    def test_validate_display_name(self) -> None:
        self.assertEqual(validate_display_name("  Alice  "), "Alice")
        for value in ("", "   ", "a\x00b", "x" * 129, None, 5):
            with self.subTest(value=value):
                with self.assertRaises(IdentityValidationError):
                    validate_display_name(value)

    def test_validate_identifier(self) -> None:
        self.assertEqual(validate_identifier("user-1"), "user-1")
        for value in ("", " user-1", "user-1 ", "a\nb", "x" * 129, 5):
            with self.subTest(value=value):
                with self.assertRaises(IdentityValidationError):
                    validate_identifier(value)

    def test_coerce_enums_and_fingerprint_policy(self) -> None:
        self.assertIs(coerce_user_status("active"), UserStatus.ACTIVE)
        self.assertIs(coerce_user_status(UserStatus.PENDING), UserStatus.PENDING)
        self.assertIs(coerce_invitation_status("revoked"), InvitationStatus.REVOKED)
        self.assertIs(coerce_fingerprint_policy("reject"), FingerprintPolicy.REJECT)
        for value in ("unknown", 1, None):
            with self.subTest(value=value):
                with self.assertRaises(IdentityValidationError):
                    coerce_user_status(value)
                with self.assertRaises(IdentityValidationError):
                    coerce_invitation_status(value)
                with self.assertRaises(IdentityValidationError):
                    coerce_fingerprint_policy(value)

    def test_is_sha256_hex(self) -> None:
        self.assertTrue(is_sha256_hex("a" * 64))
        for value in ("a" * 63, "A" * 64, "g" * 64, None, 123):
            with self.subTest(value=value):
                self.assertFalse(is_sha256_hex(value))


class UserModelTests(unittest.TestCase):
    def test_user_normalizes_fields_and_defaults(self) -> None:
        user = make_user(email=" Alice@Example.COM ", display_name=" Alice ", created_at=T0.replace(tzinfo=None))
        self.assertEqual(user.email, "alice@example.com")
        self.assertEqual(user.display_name, "Alice")
        self.assertEqual(user.status, UserStatus.ACTIVE)
        self.assertEqual(user.failed_login_count, 0)
        self.assertEqual(user.created_at, T0)
        self.assertTrue(user.is_active)

    def test_user_is_frozen(self) -> None:
        user = make_user()
        with self.assertRaises(FrozenInstanceError):
            user.email = "other@example.com"  # type: ignore[misc]

    def test_user_rejects_bad_fields(self) -> None:
        with self.assertRaises(IdentityValidationError):
            make_user(failed_login_count=-1)
        with self.assertRaises(IdentityValidationError):
            make_user(failed_login_count=True)
        with self.assertRaises(IdentityValidationError):
            make_user(status="unknown")
        with self.assertRaises(InvalidEmailError):
            make_user(email="bad")
        with self.assertRaises(IdentityValidationError):
            make_user(locked_until="soon")

    def test_user_lock_boundaries(self) -> None:
        user = make_user(locked_until=T0)
        self.assertTrue(user.is_locked(T0 - timedelta(microseconds=1)))
        self.assertFalse(user.is_locked(T0))
        self.assertFalse(user.is_locked(T0 + timedelta(seconds=1)))
        self.assertFalse(make_user().is_locked(T0))

    def test_user_round_trip(self) -> None:
        user = make_user(
            last_login_at=T0 + timedelta(minutes=1),
            failed_login_count=2,
            locked_until=T0 + timedelta(minutes=5),
        )
        data = user.to_dict()
        self.assertEqual(User.from_dict(data), user)

    def test_user_from_dict_rejects_corruption(self) -> None:
        data = make_user().to_dict()
        for key in ("id", "email", "display_name", "created_at"):
            corrupted = dict(data)
            corrupted.pop(key)
            with self.subTest(key=key):
                with self.assertRaises(IdentityValidationError):
                    User.from_dict(corrupted)
        bad_time = dict(data, created_at="not-a-date")
        with self.assertRaises(IdentityValidationError):
            User.from_dict(bad_time)


class SessionModelTests(unittest.TestCase):
    def test_session_activity_and_expiry_boundaries(self) -> None:
        session = make_session()
        self.assertTrue(session.is_active(T0))
        self.assertTrue(session.is_active(T0 + timedelta(hours=1) - timedelta(microseconds=1)))
        self.assertFalse(session.is_active(T0 + timedelta(hours=1)))
        self.assertFalse(make_session(revoked=True).is_active(T0))

    def test_session_absolute_cap_overrides_later_sliding_expiry(self) -> None:
        session = make_session(
            expires_at=T0 + timedelta(hours=5),
            absolute_expires_at=T0 + timedelta(hours=2),
        )
        self.assertTrue(session.is_active(T0 + timedelta(hours=1, minutes=59)))
        self.assertFalse(session.is_active(T0 + timedelta(hours=2)))

    def test_session_normalizes_naive_datetimes(self) -> None:
        session = make_session(
            created_at=T0.replace(tzinfo=None),
            expires_at=(T0 + timedelta(hours=1)).replace(tzinfo=None),
            last_seen_at=T0.replace(tzinfo=None),
            absolute_expires_at=(T0 + timedelta(hours=2)).replace(tzinfo=None),
        )
        self.assertEqual(session.created_at, T0)
        self.assertEqual(session.expires_at, T0 + timedelta(hours=1))
        self.assertEqual(session.absolute_expires_at, T0 + timedelta(hours=2))

    def test_session_rejects_bad_values(self) -> None:
        with self.assertRaises(IdentityValidationError):
            make_session(expires_at=T0 - timedelta(seconds=1))
        with self.assertRaises(IdentityValidationError):
            make_session(absolute_expires_at=T0 - timedelta(seconds=1))
        with self.assertRaises(IdentityValidationError):
            make_session(revoked="yes")
        with self.assertRaises(IdentityValidationError):
            make_session(ip="bad\nip")
        with self.assertRaises(IdentityValidationError):
            make_session(user_agent="x" * 513)

    def test_session_round_trip(self) -> None:
        session = make_session(
            ip="203.0.113.5",
            user_agent="Mozilla/5.0",
            revoked=True,
        )
        self.assertEqual(Session.from_dict(session.to_dict()), session)

    def test_session_from_dict_rejects_missing_times(self) -> None:
        data = make_session().to_dict()
        for key in ("created_at", "expires_at", "last_seen_at"):
            corrupted = dict(data)
            corrupted.pop(key)
            with self.subTest(key=key):
                with self.assertRaises(IdentityValidationError):
                    Session.from_dict(corrupted)


class InvitationModelTests(unittest.TestCase):
    def test_invitation_requires_sha256_hash_not_raw_token(self) -> None:
        for bad_hash in ("raw-token", "a" * 63, "A" * 64, "g" * 64, None):
            with self.subTest(bad_hash=bad_hash):
                with self.assertRaises(IdentityValidationError):
                    make_invitation(token_hash=bad_hash)
        self.assertEqual(make_invitation().token_hash, TOKEN_HASH)

    def test_invitation_normalizes_and_validates_consistency(self) -> None:
        invitation = make_invitation(email=" BOB@Example.COM ")
        self.assertEqual(invitation.email, "bob@example.com")
        accepted = make_invitation(
            status=InvitationStatus.ACCEPTED,
            accepted_at=T0 + timedelta(minutes=1),
        )
        self.assertEqual(accepted.status, InvitationStatus.ACCEPTED)
        with self.assertRaises(IdentityValidationError):
            make_invitation(status=InvitationStatus.ACCEPTED)
        with self.assertRaises(IdentityValidationError):
            make_invitation(accepted_at=T0)
        with self.assertRaises(IdentityValidationError):
            make_invitation(resend_count=-1)
        with self.assertRaises(IdentityValidationError):
            make_invitation(expires_at=T0 - timedelta(seconds=1))

    def test_invitation_pending_and_expiry_boundaries(self) -> None:
        invitation = make_invitation()
        self.assertTrue(invitation.is_pending(T0))
        self.assertFalse(invitation.is_expired(T0))
        self.assertTrue(invitation.is_pending(invitation.expires_at - timedelta(microseconds=1)))
        self.assertFalse(invitation.is_pending(invitation.expires_at))
        self.assertTrue(invitation.is_expired(invitation.expires_at))
        self.assertTrue(make_invitation(status=InvitationStatus.EXPIRED).is_expired(T0))
        accepted = make_invitation(
            status=InvitationStatus.ACCEPTED,
            accepted_at=T0,
        )
        self.assertFalse(accepted.is_pending(T0))
        self.assertFalse(accepted.is_expired(invitation.expires_at + timedelta(days=1)))

    def test_invitation_round_trip(self) -> None:
        invitation = make_invitation(
            status=InvitationStatus.ACCEPTED,
            accepted_at=T0 + timedelta(minutes=5),
            resend_count=1,
            last_resent_at=T0 + timedelta(minutes=1),
        )
        self.assertEqual(Invitation.from_dict(invitation.to_dict()), invitation)

    def test_invitation_from_dict_rejects_missing_fields(self) -> None:
        data = make_invitation().to_dict()
        for key in ("id", "email", "tenant_id", "role", "token_hash", "invited_by", "created_at", "expires_at"):
            corrupted = dict(data)
            corrupted.pop(key)
            with self.subTest(key=key):
                with self.assertRaises(IdentityValidationError):
                    Invitation.from_dict(corrupted)

    def test_issued_invitation_hides_token_in_repr(self) -> None:
        invitation = make_invitation()
        issued = IssuedInvitation(invitation, "super-secret-token")
        self.assertNotIn("super-secret-token", repr(issued))
        with self.assertRaises(IdentityValidationError):
            IssuedInvitation(invitation, "")
        with self.assertRaises(IdentityValidationError):
            IssuedInvitation(invitation, 123)  # type: ignore[arg-type]

    def test_login_attempt_round_trip_and_validation(self) -> None:
        attempt = LoginAttempt(
            email=" Alice@Example.COM ",
            succeeded=False,
            attempted_at=T0,
            user_id="user-1",
            ip="203.0.113.5",
            user_agent="agent",
            reason="invalid_password",
        )
        self.assertEqual(attempt.email, "alice@example.com")
        self.assertEqual(LoginAttempt.from_dict(attempt.to_dict()), attempt)
        with self.assertRaises(IdentityValidationError):
            LoginAttempt("alice@example.com", "yes", T0)  # type: ignore[arg-type]
        with self.assertRaises(IdentityValidationError):
            LoginAttempt("alice@example.com", True, T0, user_id=" bad")
        with self.assertRaises(IdentityValidationError):
            LoginAttempt("alice@example.com", True, T0, reason="x" * 65)


class PasswordPolicyTests(unittest.TestCase):
    def test_policy_defaults_and_parameter_validation(self) -> None:
        policy = PasswordPolicy()
        self.assertEqual(policy.min_length, 12)
        self.assertEqual(policy.max_length, 128)
        self.assertEqual(policy.history_size, 5)
        for kwargs in (
            {"min_length": 0},
            {"min_length": True},
            {"min_length": 20, "max_length": 10},
            {"history_size": -1},
            {"require_digit": "yes"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(IdentityValidationError):
                    PasswordPolicy(**kwargs)  # type: ignore[arg-type]

    def test_policy_reports_all_violation_codes(self) -> None:
        policy = PasswordPolicy()
        self.assertEqual([v.code for v in policy.validate("")], ["too_short", "missing_uppercase", "missing_lowercase", "missing_digit", "missing_symbol"])
        self.assertEqual([v.code for v in policy.validate("alllowercase")], ["missing_uppercase", "missing_digit", "missing_symbol"])
        self.assertEqual([v.code for v in policy.validate("A1!" + "x" * 130)], ["too_long"])
        self.assertEqual([v.code for v in policy.validate(123)], ["invalid_type"])
        self.assertEqual(policy.validate("CorrectHorse1!"), [])

    def test_policy_validate_or_raise(self) -> None:
        policy = PasswordPolicy(min_length=8)
        with self.assertRaises(WeakPasswordError) as ctx:
            policy.validate_or_raise("lower")
        self.assertIn("too_short", ctx.exception.codes)
        self.assertIn("missing_uppercase", ctx.exception.codes)
        self.assertEqual(ctx.exception.details["codes"], list(ctx.exception.codes))
        self.assertIsNone(policy.validate_or_raise("Correct1!"))

    def test_policy_relaxed_character_classes(self) -> None:
        policy = PasswordPolicy(
            min_length=6,
            require_uppercase=False,
            require_lowercase=False,
            require_digit=False,
            require_symbol=False,
            history_size=0,
        )
        self.assertEqual(policy.validate("abcdef"), [])
        self.assertEqual(policy.validate("123456"), [])
        violation = PasswordViolation("custom", "Custom message")
        self.assertEqual(violation.to_dict(), {"code": "custom", "message": "Custom message"})


if __name__ == "__main__":
    unittest.main()
