"""Standard-library tests for the identity lifecycle service and state import."""

from __future__ import annotations

import copy
import json
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.identity import (
    AccountDisabledError,
    AccountLockedError,
    AuthenticationError,
    AuthenticationResult,
    DuplicateUserError,
    IdentityError,
    IdentityService,
    IdentityValidationError,
    InvalidCredentialsError,
    InvalidEmailError,
    InvalidMfaCodeError,
    InvitationStatus,
    MfaManager,
    MfaRequiredError,
    PasswordHasher,
    PasswordPolicy,
    SessionLimitError,
    SessionManager,
    StateImportError,
    UnknownUserError,
    UserStatus,
    WeakPasswordError,
    totp_code,
)

UTC = timezone.utc
T0 = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
PASSWORD = "CorrectHorse1!"
PASSWORD_2 = "NewCorrectHorse2!"
PASSWORD_3 = "ThirdCorrectHorse3!"


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now = self.now + timedelta(**kwargs)


class RecordingHasher(PasswordHasher):
    def __init__(self) -> None:
        super().__init__(iterations=1000)
        self.dummy_calls = 0

    def verify_dummy(self, password: str) -> None:
        self.dummy_calls += 1
        super().verify_dummy(password)


def make_service(
    clock: Clock | None = None,
    *,
    hasher: PasswordHasher | None = None,
    policy: PasswordPolicy | None = None,
    **kwargs: object,
) -> IdentityService:
    values: dict[str, object] = {
        "clock": clock or Clock(),
        "password_hasher": hasher or PasswordHasher(iterations=1000),
        "password_policy": policy or PasswordPolicy(),
    }
    values.update(kwargs)
    return IdentityService(**values)  # type: ignore[arg-type]


class RegistrationTests(unittest.TestCase):
    def test_register_normalizes_email_and_hashes_password(self) -> None:
        clock = Clock()
        service = make_service(clock)
        user = service.register_user(" Alice@Example.COM ", PASSWORD)
        self.assertEqual(user.email, "alice@example.com")
        self.assertEqual(user.display_name, "alice")
        self.assertEqual(user.status, UserStatus.ACTIVE)
        self.assertEqual(user.created_at, T0)
        self.assertIsNone(user.last_login_at)
        self.assertEqual(user.failed_login_count, 0)
        self.assertTrue(user.id.startswith("user_"))
        state = service.export_state()
        credential = state["credentials"][0]
        self.assertNotEqual(credential["password_hash"], PASSWORD)
        self.assertTrue(service.password_hasher.verify(PASSWORD, credential["password_hash"]))
        self.assertEqual(credential["password_history"], [credential["password_hash"]])
        self.assertNotIn(PASSWORD, json.dumps(state))

    def test_register_explicit_fields(self) -> None:
        service = make_service()
        user = service.register_user(
            "alice@example.com",
            PASSWORD,
            display_name="  Alice Adams  ",
            user_id="user-custom",
            status=UserStatus.PENDING,
        )
        self.assertEqual(user.id, "user-custom")
        self.assertEqual(user.display_name, "Alice Adams")
        self.assertEqual(user.status, UserStatus.PENDING)
        self.assertEqual(service.get_user("user-custom"), user)

    def test_register_policy_violations(self) -> None:
        service = make_service()
        with self.assertRaises(WeakPasswordError) as ctx:
            service.register_user("alice@example.com", "short")
        self.assertIn("too_short", ctx.exception.codes)
        with self.assertRaises(WeakPasswordError) as ctx:
            service.register_user("alice@example.com", 123)  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.codes, ("invalid_type",))
        with self.assertRaises(WeakPasswordError):
            service.register_user("alice@example.com", "alllowercaseonly")

    def test_register_duplicate_email_is_case_insensitive(self) -> None:
        service = make_service()
        first = service.register_user("alice@example.com", PASSWORD)
        with self.assertRaises(DuplicateUserError) as ctx:
            service.register_user("ALICE@example.com", PASSWORD_2)
        self.assertEqual(ctx.exception.email, "alice@example.com")
        self.assertEqual(ctx.exception.user_id, first.id)

    def test_register_duplicate_explicit_id(self) -> None:
        service = make_service()
        service.register_user("alice@example.com", PASSWORD, user_id="user-1")
        with self.assertRaises(DuplicateUserError) as ctx:
            service.register_user("bob@example.com", PASSWORD, user_id="user-1")
        self.assertEqual(ctx.exception.user_id, "user-1")

    def test_register_custom_id_factory_and_collision(self) -> None:
        values = iter(["u-1", "u-2"])
        service = make_service(id_factory=lambda: next(values))
        first = service.register_user("alice@example.com", PASSWORD)
        second = service.register_user("bob@example.com", PASSWORD)
        self.assertEqual((first.id, second.id), ("u-1", "u-2"))
        fixed = make_service(id_factory=lambda: "same")
        fixed.register_user("alice@example.com", PASSWORD)
        with self.assertRaises(IdentityError) as ctx:
            fixed.register_user("bob@example.com", PASSWORD)
        self.assertEqual(ctx.exception.details["reason"], "user_id_collision")

    def test_register_invalid_email(self) -> None:
        service = make_service()
        with self.assertRaises(InvalidEmailError):
            service.register_user("not-an-email", PASSWORD)


class AuthenticationTests(unittest.TestCase):
    def test_authenticate_success_creates_session_and_attempt(self) -> None:
        clock = Clock()
        service = make_service(clock)
        user = service.register_user("alice@example.com", PASSWORD)
        result = service.authenticate(
            "ALICE@example.com",
            PASSWORD,
            ip="203.0.113.5",
            user_agent="agent-1",
        )
        self.assertIsInstance(result, AuthenticationResult)
        self.assertEqual(result.user.last_login_at, T0)
        self.assertEqual(result.user.failed_login_count, 0)
        self.assertFalse(result.mfa_verified)
        assert result.session is not None
        self.assertTrue(service.sessions.is_active(result.session.id))
        self.assertEqual(result.session.ip, "203.0.113.5")
        self.assertEqual(result.session.user_agent, "agent-1")
        attempts = service.list_login_attempts(user_id=user.id)
        self.assertEqual(len(attempts), 1)
        self.assertTrue(attempts[0].succeeded)
        self.assertIsNone(attempts[0].reason)

    def test_authenticate_unknown_user_uses_dummy_hash(self) -> None:
        hasher = RecordingHasher()
        service = make_service(hasher=hasher)
        with self.assertRaises(UnknownUserError) as ctx:
            service.authenticate("ghost@example.com", PASSWORD)
        self.assertIsInstance(ctx.exception, InvalidCredentialsError)
        self.assertIsInstance(ctx.exception, AuthenticationError)
        self.assertEqual(ctx.exception.message, "Invalid email or password")
        self.assertEqual(hasher.dummy_calls, 1)
        attempts = service.list_login_attempts()
        self.assertEqual(attempts[0].reason, "unknown_user")
        self.assertIsNone(attempts[0].user_id)

    def test_authenticate_wrong_password_increments_failures(self) -> None:
        clock = Clock()
        service = make_service(clock, max_failed_logins=5)
        user = service.register_user("alice@example.com", PASSWORD)
        for expected in range(1, 5):
            with self.assertRaises(InvalidCredentialsError) as ctx:
                service.authenticate("alice@example.com", "WrongPassword1!")
            self.assertEqual(ctx.exception.reason, "invalid_password")
            updated = service.get_user(user.id)
            assert updated is not None
            self.assertEqual(updated.failed_login_count, expected)
            self.assertIsNone(updated.locked_until)

    def test_authenticate_lockout_at_threshold(self) -> None:
        clock = Clock()
        service = make_service(
            clock,
            max_failed_logins=3,
            lockout_base=timedelta(seconds=30),
        )
        user = service.register_user("alice@example.com", PASSWORD)
        for _ in range(2):
            with self.assertRaises(InvalidCredentialsError):
                service.authenticate("alice@example.com", "WrongPassword1!")
        with self.assertRaises(AccountLockedError) as ctx:
            service.authenticate("alice@example.com", "WrongPassword1!")
        self.assertEqual(ctx.exception.user_id, user.id)
        self.assertEqual(ctx.exception.locked_until, T0 + timedelta(seconds=30))
        self.assertEqual(ctx.exception.retry_after_seconds, 30.0)
        updated = service.get_user(user.id)
        assert updated is not None
        self.assertEqual(updated.failed_login_count, 3)
        self.assertEqual(updated.locked_until, T0 + timedelta(seconds=30))
        self.assertTrue(updated.is_locked(T0))
        self.assertEqual(service.list_login_attempts()[-1].reason, "locked_out")

    def test_authenticate_locked_account_rejected_before_expiry(self) -> None:
        clock = Clock()
        service = make_service(clock, max_failed_logins=1, lockout_base=timedelta(seconds=30))
        user = service.register_user("alice@example.com", PASSWORD)
        with self.assertRaises(AccountLockedError):
            service.authenticate("alice@example.com", "WrongPassword1!")
        clock.advance(seconds=29)
        with self.assertRaises(AccountLockedError) as ctx:
            service.authenticate("alice@example.com", PASSWORD)
        self.assertAlmostEqual(ctx.exception.retry_after_seconds, 1.0)
        updated = service.get_user(user.id)
        assert updated is not None
        self.assertEqual(updated.failed_login_count, 1)
        self.assertEqual(service.list_login_attempts()[-1].reason, "locked")

    def test_authenticate_lockout_boundary_unlocks_on_success(self) -> None:
        clock = Clock()
        service = make_service(clock, max_failed_logins=1, lockout_base=timedelta(seconds=30))
        user = service.register_user("alice@example.com", PASSWORD)
        with self.assertRaises(AccountLockedError):
            service.authenticate("alice@example.com", "WrongPassword1!")
        clock.advance(seconds=30)
        result = service.authenticate("alice@example.com", PASSWORD)
        self.assertEqual(result.user.failed_login_count, 0)
        self.assertIsNone(result.user.locked_until)
        self.assertEqual(result.user.last_login_at, T0 + timedelta(seconds=30))

    def test_authenticate_exponential_lockout_and_cap(self) -> None:
        clock = Clock()
        service = make_service(
            clock,
            max_failed_logins=2,
            lockout_base=timedelta(seconds=10),
            lockout_max=timedelta(seconds=25),
        )
        service.register_user("alice@example.com", PASSWORD)
        with self.assertRaises(InvalidCredentialsError):
            service.authenticate("alice@example.com", "WrongPassword1!")
        with self.assertRaises(AccountLockedError) as first:
            service.authenticate("alice@example.com", "WrongPassword1!")
        self.assertEqual(first.exception.locked_until, T0 + timedelta(seconds=10))
        clock.advance(seconds=10)
        with self.assertRaises(AccountLockedError) as second:
            service.authenticate("alice@example.com", "WrongPassword1!")
        self.assertEqual(second.exception.retry_after_seconds, 20.0)
        self.assertEqual(second.exception.locked_until, T0 + timedelta(seconds=30))
        clock.advance(seconds=20)
        with self.assertRaises(AccountLockedError) as third:
            service.authenticate("alice@example.com", "WrongPassword1!")
        self.assertEqual(third.exception.retry_after_seconds, 25.0)
        self.assertEqual(third.exception.locked_until, T0 + timedelta(seconds=55))
        clock.advance(seconds=25)
        result = service.authenticate("alice@example.com", PASSWORD)
        self.assertEqual(result.user.failed_login_count, 0)

    def test_authenticate_success_resets_failure_count(self) -> None:
        service = make_service(max_failed_logins=3)
        user = service.register_user("alice@example.com", PASSWORD)
        for _ in range(2):
            with self.assertRaises(InvalidCredentialsError):
                service.authenticate("alice@example.com", "WrongPassword1!")
        service.authenticate("alice@example.com", PASSWORD)
        with self.assertRaises(InvalidCredentialsError):
            service.authenticate("alice@example.com", "WrongPassword1!")
        updated = service.get_user(user.id)
        assert updated is not None
        self.assertEqual(updated.failed_login_count, 1)

    def test_authenticate_disabled_and_pending_users_rejected(self) -> None:
        service = make_service()
        pending = service.register_user(
            "pending@example.com",
            PASSWORD,
            status=UserStatus.PENDING,
        )
        with self.assertRaises(AccountDisabledError) as ctx:
            service.authenticate("pending@example.com", PASSWORD)
        self.assertEqual(ctx.exception.status, "pending")
        active = service.register_user("active@example.com", PASSWORD)
        service.disable_user(active.id)
        with self.assertRaises(AccountDisabledError) as ctx:
            service.authenticate("active@example.com", PASSWORD)
        self.assertEqual(ctx.exception.status, "disabled")
        with self.assertRaises(InvalidCredentialsError):
            service.authenticate("active@example.com", "WrongPassword1!")
        self.assertIsNotNone(service.get_user(pending.id))

    def test_authenticate_without_session_creation(self) -> None:
        service = make_service()
        service.register_user("alice@example.com", PASSWORD)
        result = service.authenticate("alice@example.com", PASSWORD, create_session=False)
        self.assertIsNone(result.session)
        self.assertEqual(result.user.last_login_at, T0)

    def test_authenticate_session_limit_propagates(self) -> None:
        clock = Clock()
        sessions = SessionManager(
            clock=clock,
            max_sessions_per_user=1,
            evict_oldest=False,
        )
        service = make_service(clock, session_manager=sessions)
        service.register_user("alice@example.com", PASSWORD)
        service.authenticate("alice@example.com", PASSWORD)
        with self.assertRaises(SessionLimitError):
            service.authenticate("alice@example.com", PASSWORD)

    def test_authenticate_rehashes_password_on_login(self) -> None:
        service = make_service()
        user = service.register_user("alice@example.com", PASSWORD)
        before = service.export_state()["credentials"][0]["password_hash"]
        service.password_hasher = PasswordHasher(iterations=2000)
        service.authenticate("alice@example.com", PASSWORD)
        after = service.export_state()["credentials"][0]["password_hash"]
        self.assertNotEqual(before, after)
        self.assertFalse(service.password_hasher.needs_rehash(after))
        self.assertTrue(service.password_hasher.verify(PASSWORD, after))
        history = service.export_state()["credentials"][0]["password_history"]
        self.assertEqual(history[0], after)
        self.assertEqual(len(history), 1)
        self.assertEqual(service.get_user(user.id).last_login_at, T0)  # type: ignore[union-attr]

    def test_authenticate_mfa_required_and_verified(self) -> None:
        clock = Clock()
        service = make_service(clock)
        user = service.register_user("alice@example.com", PASSWORD)
        setup = service.mfa.enroll(user.id)
        service.mfa.confirm_enrollment(
            user.id,
            totp_code(setup.enrollment.secret, clock.now),
        )
        clock.advance(seconds=30)
        with self.assertRaises(MfaRequiredError):
            service.authenticate("alice@example.com", PASSWORD)
        self.assertEqual(service.list_login_attempts()[-1].reason, "mfa_required")
        with self.assertRaises(InvalidMfaCodeError):
            service.authenticate("alice@example.com", PASSWORD, mfa_code="000000")
        self.assertEqual(service.list_login_attempts()[-1].reason, "invalid_mfa")
        code = totp_code(setup.enrollment.secret, clock.now)
        result = service.authenticate("alice@example.com", PASSWORD, mfa_code=code)
        self.assertTrue(result.mfa_verified)
        self.assertEqual(service.list_login_attempts()[-1].reason, "mfa")


class PasswordChangeTests(unittest.TestCase):
    def test_change_password_verifies_current(self) -> None:
        service = make_service()
        user = service.register_user("alice@example.com", PASSWORD)
        before = service.export_state()["credentials"][0]["password_hash"]
        with self.assertRaises(InvalidCredentialsError) as ctx:
            service.change_password(user.id, "WrongPassword1!", PASSWORD_2)
        self.assertEqual(ctx.exception.reason, "invalid_current_password")
        with self.assertRaises(WeakPasswordError):
            service.change_password(user.id, PASSWORD, "short")
        self.assertEqual(service.export_state()["credentials"][0]["password_hash"], before)

    def test_change_password_history_reuse_and_window(self) -> None:
        policy = PasswordPolicy(history_size=2)
        service = make_service(policy=policy)
        user = service.register_user("alice@example.com", PASSWORD)
        service.change_password(user.id, PASSWORD, PASSWORD_2)
        with self.assertRaises(WeakPasswordError) as ctx:
            service.change_password(user.id, PASSWORD_2, PASSWORD)
        self.assertIn("password_reused", ctx.exception.codes)
        with self.assertRaises(WeakPasswordError) as ctx:
            service.change_password(user.id, PASSWORD_2, PASSWORD_2)
        self.assertIn("password_reused", ctx.exception.codes)
        service.change_password(user.id, PASSWORD_2, PASSWORD_3)
        service.change_password(user.id, PASSWORD_3, PASSWORD)
        with self.assertRaises(InvalidCredentialsError):
            service.authenticate("alice@example.com", PASSWORD_3, create_session=False)
        service.authenticate("alice@example.com", PASSWORD, create_session=False)

    def test_change_password_revokes_other_sessions(self) -> None:
        service = make_service()
        user = service.register_user("alice@example.com", PASSWORD)
        sessions = [
            service.authenticate("alice@example.com", PASSWORD).session
            for _ in range(3)
        ]
        assert all(session is not None for session in sessions)
        kept = sessions[1].id  # type: ignore[union-attr]
        service.change_password(user.id, PASSWORD, PASSWORD_2, keep_session_id=kept)
        self.assertFalse(service.sessions.is_active(sessions[0].id))  # type: ignore[union-attr]
        self.assertTrue(service.sessions.is_active(kept))
        self.assertFalse(service.sessions.is_active(sessions[2].id))  # type: ignore[union-attr]
        service.change_password(user.id, PASSWORD_2, PASSWORD_3)
        self.assertFalse(service.sessions.is_active(kept))

    def test_change_password_unknown_user(self) -> None:
        service = make_service()
        with self.assertRaises(UnknownUserError):
            service.change_password("missing", PASSWORD, PASSWORD_2)

    def test_change_password_history_zero_allows_reuse(self) -> None:
        service = make_service(policy=PasswordPolicy(history_size=0))
        user = service.register_user("alice@example.com", PASSWORD)
        service.change_password(user.id, PASSWORD, PASSWORD)
        result = service.authenticate("alice@example.com", PASSWORD, create_session=False)
        self.assertEqual(result.user.id, user.id)
        self.assertEqual(service.export_state()["credentials"][0]["password_history"], [])

    def test_change_password_updates_authentication(self) -> None:
        service = make_service()
        user = service.register_user("alice@example.com", PASSWORD)
        service.change_password(user.id, PASSWORD, PASSWORD_2)
        with self.assertRaises(InvalidCredentialsError):
            service.authenticate("alice@example.com", PASSWORD, create_session=False)
        result = service.authenticate("alice@example.com", PASSWORD_2, create_session=False)
        self.assertEqual(result.user.id, user.id)


class UserLifecycleTests(unittest.TestCase):
    def test_disable_user_revokes_sessions_and_blocks_auth(self) -> None:
        service = make_service()
        user = service.register_user("alice@example.com", PASSWORD)
        first = service.authenticate("alice@example.com", PASSWORD).session
        second = service.authenticate("alice@example.com", PASSWORD).session
        disabled = service.disable_user(user.id)
        self.assertEqual(disabled.status, UserStatus.DISABLED)
        assert first is not None and second is not None
        self.assertFalse(service.sessions.is_active(first.id))
        self.assertFalse(service.sessions.is_active(second.id))
        with self.assertRaises(AccountDisabledError):
            service.authenticate("alice@example.com", PASSWORD)
        with self.assertRaises(UnknownUserError):
            service.disable_user("missing")

    def test_enable_user_reactivates_and_clears_lockout(self) -> None:
        clock = Clock()
        service = make_service(clock, max_failed_logins=1, lockout_base=timedelta(seconds=30))
        user = service.register_user("alice@example.com", PASSWORD)
        session = service.authenticate("alice@example.com", PASSWORD).session
        with self.assertRaises(AccountLockedError):
            service.authenticate("alice@example.com", "WrongPassword1!")
        service.disable_user(user.id)
        enabled = service.enable_user(user.id)
        self.assertEqual(enabled.status, UserStatus.ACTIVE)
        self.assertEqual(enabled.failed_login_count, 0)
        self.assertIsNone(enabled.locked_until)
        assert session is not None
        self.assertFalse(service.sessions.is_active(session.id))
        result = service.authenticate("alice@example.com", PASSWORD)
        self.assertEqual(result.user.id, user.id)

    def test_enable_unknown_user_raises(self) -> None:
        service = make_service()
        with self.assertRaises(UnknownUserError):
            service.enable_user("missing")

    def test_get_user_and_get_user_by_email(self) -> None:
        service = make_service()
        user = service.register_user("alice@example.com", PASSWORD)
        self.assertEqual(service.get_user(user.id), user)
        self.assertIsNone(service.get_user("missing"))
        self.assertEqual(service.get_user_by_email("ALICE@example.com"), user)
        self.assertIsNone(service.get_user_by_email("nobody@example.com"))
        with self.assertRaises(InvalidEmailError):
            service.get_user_by_email("bad")

    def test_login_attempts_filtering_and_limit(self) -> None:
        clock = Clock()
        service = make_service(clock)
        user = service.register_user("alice@example.com", PASSWORD)
        with self.assertRaises(UnknownUserError):
            service.authenticate("ghost@example.com", PASSWORD)
        with self.assertRaises(InvalidCredentialsError):
            service.authenticate("alice@example.com", "WrongPassword1!")
        service.authenticate("alice@example.com", PASSWORD)
        self.assertEqual(len(service.list_login_attempts()), 3)
        self.assertEqual(len(service.list_login_attempts(email="ALICE@example.com")), 2)
        self.assertEqual(len(service.list_login_attempts(user_id=user.id)), 2)
        self.assertEqual(len(service.list_login_attempts(limit=1)), 1)
        self.assertEqual(service.list_login_attempts(limit=0), [])
        with self.assertRaises(IdentityValidationError):
            service.list_login_attempts(limit=-1)


class StateExportImportTests(unittest.TestCase):
    def build_stateful_service(self) -> tuple[Clock, IdentityService, str, tuple[str, ...]]:
        clock = Clock()
        service = make_service(clock)
        user = service.register_user("alice@example.com", PASSWORD, display_name="Alice")
        service.authenticate("alice@example.com", PASSWORD)
        setup = service.mfa.enroll(user.id)
        service.mfa.confirm_enrollment(user.id, totp_code(setup.enrollment.secret, clock.now))
        clock.advance(seconds=30)
        invitation = service.invitations.create_invitation(
            "bob@example.com",
            "tenant-1",
            "editor",
            user.id,
        )
        with self.assertRaises(InvalidCredentialsError):
            service.authenticate("alice@example.com", "WrongPassword1!")
        return clock, service, invitation.token, setup.backup_codes

    def test_export_state_is_json_serializable_and_hashes_only(self) -> None:
        _, service, invitation_token, backup_codes = self.build_stateful_service()
        state = service.export_state()
        encoded = json.dumps(state)
        self.assertEqual(state["schema_version"], 1)
        self.assertNotIn(PASSWORD, encoded)
        self.assertNotIn(invitation_token, encoded)
        for code in backup_codes:
            self.assertNotIn(code, encoded)
        self.assertIn(service.export_state()["invitations"][0]["token_hash"], encoded)
        self.assertIn(service.export_state()["credentials"][0]["password_hash"], encoded)
        self.assertEqual(service.export_state_json(), json.dumps(state, sort_keys=True))

    def test_export_import_round_trip_restores_all_state(self) -> None:
        clock, service, invitation_token, _ = self.build_stateful_service()
        exported = service.export_state()
        restored = make_service(clock)
        restored.import_state(json.dumps(exported))
        self.assertEqual(restored.export_state(), exported)
        user = restored.get_user_by_email("alice@example.com")
        assert user is not None
        self.assertEqual(restored.get_user(user.id), user)
        self.assertEqual(len(restored.sessions.list_active_sessions(user.id)), 1)
        accepted = restored.invitations.accept(invitation_token, email="bob@example.com")
        self.assertEqual(accepted.status, InvitationStatus.ACCEPTED)
        setup = restored.mfa.get_enrollment(user.id)
        assert setup is not None
        code = totp_code(setup.secret, clock.now)
        result = restored.authenticate("alice@example.com", PASSWORD, mfa_code=code)
        self.assertTrue(result.mfa_verified)
        self.assertEqual(restored.list_login_attempts(user_id=user.id)[-1].reason, "mfa")

    def test_import_state_accepts_json_string_and_bytes(self) -> None:
        _, service, _, _ = self.build_stateful_service()
        encoded = service.export_state_json()
        from_string = make_service()
        from_string.import_state(encoded)
        from_bytes = make_service()
        from_bytes.import_state(encoded.encode("utf-8"))
        self.assertEqual(from_string.export_state(), service.export_state())
        self.assertEqual(from_bytes.export_state(), service.export_state())

    def test_import_state_rejects_invalid_json_and_types(self) -> None:
        service = make_service()
        for value, reason in (
            ("not json", "invalid_json"),
            (b"\xff\xfe", "invalid_json"),
            ("[]", "invalid_type"),
            ([], "invalid_type"),
            (123, "invalid_type"),
        ):
            with self.subTest(value=value):
                with self.assertRaises(StateImportError) as ctx:
                    service.import_state(value)  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.reason, reason)

    def test_import_state_rejects_unsupported_schema_version(self) -> None:
        _, service, _, _ = self.build_stateful_service()
        base = service.export_state()
        for version in (None, 2, True, "1"):
            state = dict(base)
            if version is None:
                state.pop("schema_version")
            else:
                state["schema_version"] = version
            with self.subTest(version=version):
                with self.assertRaises(StateImportError) as ctx:
                    service.import_state(state)
                self.assertEqual(ctx.exception.reason, "unsupported_version")

    def test_import_state_rejects_missing_required_fields(self) -> None:
        _, service, _, _ = self.build_stateful_service()
        before = service.export_state()
        for key in ("users", "credentials", "sessions", "invitations", "mfa", "login_attempts"):
            state = copy.deepcopy(before)
            state.pop(key)
            with self.subTest(key=key):
                with self.assertRaises(StateImportError) as ctx:
                    service.import_state(state)
                self.assertEqual(ctx.exception.field, key)
                self.assertEqual(service.export_state(), before)

    def test_import_state_rejects_corrupt_user_and_credential_atomically(self) -> None:
        _, service, _, _ = self.build_stateful_service()
        before = service.export_state()
        cases = []
        state = copy.deepcopy(before)
        state["users"][0]["email"] = "bad"
        cases.append(state)
        state = copy.deepcopy(before)
        state["users"].append(dict(state["users"][0]))
        cases.append(state)
        state = copy.deepcopy(before)
        state["credentials"][0]["password_hash"] = "bad-hash"
        cases.append(state)
        state = copy.deepcopy(before)
        state["credentials"] = []
        cases.append(state)
        state = copy.deepcopy(before)
        state["credentials"][0]["password_history"] = ["bad-hash"]
        cases.append(state)
        state = copy.deepcopy(before)
        state["credentials"].append(dict(state["credentials"][0]))
        cases.append(state)
        for corrupted in cases:
            with self.subTest(corrupted=corrupted["credentials"][:1]):
                with self.assertRaises(StateImportError):
                    service.import_state(corrupted)
                self.assertEqual(service.export_state(), before)

    def test_import_state_rejects_corrupt_related_state_atomically(self) -> None:
        _, service, _, _ = self.build_stateful_service()
        before = service.export_state()
        cases = []
        state = copy.deepcopy(before)
        state["sessions"][0]["user_id"] = "missing"
        cases.append(state)
        state = copy.deepcopy(before)
        state["sessions"].append(dict(state["sessions"][0]))
        cases.append(state)
        state = copy.deepcopy(before)
        state["invitations"][0]["token_hash"] = "raw-token"
        cases.append(state)
        state = copy.deepcopy(before)
        state["mfa"][0]["secret"] = "!!!"
        cases.append(state)
        state = copy.deepcopy(before)
        state["mfa"][0]["user_id"] = "missing"
        cases.append(state)
        state = copy.deepcopy(before)
        state["login_attempts"][0]["user_id"] = "missing"
        cases.append(state)
        for corrupted in cases:
            with self.subTest(corrupted=corrupted["login_attempts"][:1]):
                with self.assertRaises(StateImportError):
                    service.import_state(corrupted)
                self.assertEqual(service.export_state(), before)

    def test_import_state_merge_mode_adds_users_and_state(self) -> None:
        service_a = make_service()
        alice = service_a.register_user("alice@example.com", PASSWORD)
        service_a.authenticate("alice@example.com", PASSWORD)
        service_b = make_service()
        bob = service_b.register_user("bob@example.com", PASSWORD_2)
        service_b.authenticate("bob@example.com", PASSWORD_2)
        bob_state = service_b.export_state()
        service_a.import_state(bob_state, replace=False)
        merged = service_a.export_state()
        self.assertEqual({user["id"] for user in merged["users"]}, {alice.id, bob.id})
        self.assertEqual(len(merged["credentials"]), 2)
        self.assertEqual(len(merged["sessions"]), 2)
        self.assertEqual(len(merged["login_attempts"]), 2)
        with self.assertRaises(StateImportError) as ctx:
            service_a.import_state(bob_state, replace=False)
        self.assertEqual(ctx.exception.reason, "duplicate_user")

    def test_import_state_merge_rejects_conflicts_atomically(self) -> None:
        service_a = make_service()
        alice = service_a.register_user("alice@example.com", PASSWORD)
        service_a.authenticate("alice@example.com", PASSWORD)
        service_a.invitations.create_invitation("x@example.com", "t1", "viewer", alice.id)
        service_b = make_service()
        bob = service_b.register_user("bob@example.com", PASSWORD_2)
        service_b.authenticate("bob@example.com", PASSWORD_2)
        service_b.invitations.create_invitation("y@example.com", "t1", "viewer", bob.id)
        base = service_b.export_state()
        before = service_a.export_state()

        duplicate_email = copy.deepcopy(base)
        duplicate_email["users"][0]["email"] = "alice@example.com"
        duplicate_session = copy.deepcopy(base)
        duplicate_session["sessions"][0]["id"] = before["sessions"][0]["id"]
        duplicate_invitation = copy.deepcopy(base)
        duplicate_invitation["invitations"][0]["id"] = before["invitations"][0]["id"]
        for state in (duplicate_email, duplicate_session, duplicate_invitation):
            with self.subTest(state=state["users"][0]["email"]):
                with self.assertRaises(StateImportError):
                    service_a.import_state(state, replace=False)
                self.assertEqual(service_a.export_state(), before)

    def test_import_state_merge_allows_session_for_existing_user(self) -> None:
        service_a = make_service()
        alice = service_a.register_user("alice@example.com", PASSWORD)
        service_b = make_service()
        bob = service_b.register_user("bob@example.com", PASSWORD_2)
        bob_state = service_b.export_state()
        bob_state["sessions"] = [
            {
                "id": "session-for-alice",
                "user_id": alice.id,
                "created_at": T0.isoformat(),
                "expires_at": (T0 + timedelta(hours=1)).isoformat(),
                "last_seen_at": T0.isoformat(),
                "ip": None,
                "user_agent": None,
                "revoked": False,
                "absolute_expires_at": (T0 + timedelta(days=1)).isoformat(),
            }
        ]
        service_a.import_state(bob_state, replace=False)
        self.assertTrue(service_a.sessions.is_active("session-for-alice"))
        self.assertIsNotNone(service_a.get_user(bob.id))

    def test_import_state_replace_true_drops_existing_state(self) -> None:
        service = make_service()
        service.register_user("alice@example.com", PASSWORD)
        other = make_service()
        bob = other.register_user("bob@example.com", PASSWORD_2)
        service.import_state(other.export_state())
        self.assertIsNone(service.get_user_by_email("alice@example.com"))
        self.assertIsNotNone(service.get_user(bob.id))


class ServiceConstructionTests(unittest.TestCase):
    def test_constructor_validation(self) -> None:
        invalid = (
            {"clock": 123},
            {"id_factory": 123},
            {"max_failed_logins": 0},
            {"max_failed_logins": True},
            {"lockout_base": timedelta(0)},
            {"lockout_base": timedelta(seconds=10), "lockout_max": timedelta(seconds=5)},
        )
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(IdentityValidationError):
                    IdentityService(**kwargs)  # type: ignore[arg-type]

    def test_custom_managers_are_exposed_and_used(self) -> None:
        clock = Clock()
        sessions = SessionManager(clock=clock, token_factory=lambda: "custom-session")
        service = make_service(clock, session_manager=sessions)
        self.assertIs(service.sessions, sessions)
        self.assertIsInstance(service.mfa, MfaManager)
        service.register_user("alice@example.com", PASSWORD)
        result = service.authenticate("alice@example.com", PASSWORD)
        assert result.session is not None
        self.assertEqual(result.session.id, "custom-session")


if __name__ == "__main__":
    unittest.main()
