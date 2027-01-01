"""Identity lifecycle service with in-memory stores and state portability."""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from threading import RLock
from typing import Any

from ._validation import ensure_utc, utc_now, validate_identifier
from .errors import (
    AccountDisabledError,
    AccountLockedError,
    DuplicateUserError,
    IdentityError,
    IdentityValidationError,
    InvalidCredentialsError,
    MfaRequiredError,
    StateImportError,
    UnknownUserError,
    WeakPasswordError,
)
from ._state import (
    decode_state,
    parse_credentials,
    parse_invitations,
    parse_login_attempts,
    parse_mfa,
    parse_sessions,
    parse_users,
    require_list,
)
from .invitations import InvitationService
from .mfa import MfaManager
from .models import (
    LoginAttempt,
    PasswordPolicy,
    PasswordViolation,
    Session,
    User,
    UserStatus,
    normalize_email,
    validate_display_name,
)
from .passwords import (
    PasswordHasher,
    is_password_reused,
    update_password_history,
)
from .sessions import SessionManager

STATE_SCHEMA_VERSION = 1
MAX_LOGIN_ATTEMPTS_RETAINED = 10_000


@dataclass(frozen=True)
class AuthenticationResult:
    """Result of a successful authentication."""

    user: User
    session: Session | None = None
    mfa_verified: bool = False


class IdentityService:
    """In-memory user identity service for multi-tenant workspaces."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        password_policy: PasswordPolicy | None = None,
        password_hasher: PasswordHasher | None = None,
        session_manager: SessionManager | None = None,
        invitation_service: InvitationService | None = None,
        mfa_manager: MfaManager | None = None,
        id_factory: Callable[[], str] | None = None,
        max_failed_logins: int = 5,
        lockout_base: timedelta = timedelta(seconds=30),
        lockout_max: timedelta = timedelta(hours=1),
    ) -> None:
        if clock is not None and not callable(clock):
            raise IdentityValidationError("clock must be callable", details={"field": "clock"})
        if id_factory is not None and not callable(id_factory):
            raise IdentityValidationError(
                "id_factory must be callable",
                details={"field": "id_factory"},
            )
        if (
            isinstance(max_failed_logins, bool)
            or not isinstance(max_failed_logins, int)
            or max_failed_logins < 1
        ):
            raise IdentityValidationError(
                "max_failed_logins must be a positive integer",
                details={"field": "max_failed_logins"},
            )
        if not isinstance(lockout_base, timedelta) or lockout_base <= timedelta(0):
            raise IdentityValidationError(
                "lockout_base must be a positive timedelta",
                details={"field": "lockout_base"},
            )
        if not isinstance(lockout_max, timedelta) or lockout_max < lockout_base:
            raise IdentityValidationError(
                "lockout_max must be at least lockout_base",
                details={"field": "lockout_max"},
            )
        self._clock = clock
        self.password_policy = password_policy or PasswordPolicy()
        self.password_hasher = password_hasher or PasswordHasher()
        self.sessions = session_manager or SessionManager(clock=clock)
        self.invitations = invitation_service or InvitationService(clock=clock)
        self.mfa = mfa_manager or MfaManager(clock=clock)
        self._id_factory = id_factory
        self.max_failed_logins = max_failed_logins
        self.lockout_base = lockout_base
        self.lockout_max = lockout_max
        self._users: dict[str, User] = {}
        self._users_by_email: dict[str, str] = {}
        self._password_hashes: dict[str, str] = {}
        self._password_history: dict[str, tuple[str, ...]] = {}
        self._login_attempts: list[LoginAttempt] = []
        self._lock = RLock()

    def _now(self) -> datetime:
        raw = self._clock() if self._clock is not None else utc_now()
        return ensure_utc(raw, field_name="clock")

    def _allocate_user_id(self) -> str:
        for _ in range(10):
            raw = (
                self._id_factory()
                if self._id_factory is not None
                else f"user_{secrets.token_urlsafe(16)}"
            )
            candidate = validate_identifier(raw, field_name="user_id")
            if candidate not in self._users:
                return candidate
        raise IdentityError(
            "Unable to allocate a unique user identifier",
            details={"reason": "user_id_collision"},
        )

    def _record_attempt(
        self,
        *,
        email: str,
        succeeded: bool,
        attempted_at: datetime,
        user_id: str | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
        reason: str | None = None,
    ) -> None:
        self._login_attempts.append(
            LoginAttempt(
                email=email,
                succeeded=succeeded,
                attempted_at=attempted_at,
                user_id=user_id,
                ip=ip,
                user_agent=user_agent,
                reason=reason,
            )
        )
        if len(self._login_attempts) > MAX_LOGIN_ATTEMPTS_RETAINED:
            self._login_attempts = self._login_attempts[-MAX_LOGIN_ATTEMPTS_RETAINED:]

    def register_user(
        self,
        email: str,
        password: str,
        *,
        display_name: str | None = None,
        user_id: str | None = None,
        status: UserStatus | str = UserStatus.ACTIVE,
    ) -> User:
        """Register a user after enforcing password policy and uniqueness."""

        normalized_email = normalize_email(email)
        violations = self.password_policy.validate(password)
        if violations:
            raise WeakPasswordError(violations)
        if display_name is None:
            name = normalized_email.split("@", 1)[0]
        else:
            name = validate_display_name(display_name)
        with self._lock:
            if normalized_email in self._users_by_email:
                raise DuplicateUserError(
                    normalized_email,
                    user_id=self._users_by_email[normalized_email],
                )
            if user_id is not None:
                uid = validate_identifier(user_id, field_name="user_id")
                if uid in self._users:
                    raise DuplicateUserError(normalized_email, user_id=uid)
            else:
                uid = self._allocate_user_id()
            password_hash = self.password_hasher.hash(password)
            now = self._now()
            user = User(
                id=uid,
                email=normalized_email,
                display_name=name,
                status=status,
                created_at=now,
                last_login_at=None,
                failed_login_count=0,
                locked_until=None,
            )
            self._users[uid] = user
            self._users_by_email[normalized_email] = uid
            self._password_hashes[uid] = password_hash
            self._password_history[uid] = update_password_history(
                (),
                password_hash,
                size=self.password_policy.history_size,
            )
            return user

    def authenticate(
        self,
        email: str,
        password: str,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
        create_session: bool = True,
        mfa_code: str | None = None,
    ) -> AuthenticationResult:
        """Authenticate a user with lockout, timing parity, and MFA checks."""

        normalized_email = normalize_email(email)
        with self._lock:
            now = self._now()
            user_id = self._users_by_email.get(normalized_email)
            if user_id is None:
                self.password_hasher.verify_dummy(password)
                self._record_attempt(
                    email=normalized_email,
                    succeeded=False,
                    attempted_at=now,
                    ip=ip,
                    user_agent=user_agent,
                    reason="unknown_user",
                )
                raise UnknownUserError(normalized_email, operation="authenticate")
            user = self._users[user_id]
            if user.locked_until is not None and now < user.locked_until:
                self._record_attempt(
                    email=normalized_email,
                    succeeded=False,
                    attempted_at=now,
                    user_id=user_id,
                    ip=ip,
                    user_agent=user_agent,
                    reason="locked",
                )
                raise AccountLockedError(
                    user_id,
                    locked_until=user.locked_until,
                    retry_after_seconds=(user.locked_until - now).total_seconds(),
                )
            if user.locked_until is not None and now >= user.locked_until:
                user = replace(user, locked_until=None)
                self._users[user_id] = user
            if not self.password_hasher.verify(password, self._password_hashes[user_id]):
                new_count = user.failed_login_count + 1
                if new_count >= self.max_failed_logins:
                    exponent = min(new_count - self.max_failed_logins, 30)
                    duration_seconds = min(
                        self.lockout_base.total_seconds() * (2**exponent),
                        self.lockout_max.total_seconds(),
                    )
                    duration = timedelta(seconds=duration_seconds)
                    locked_until = now + duration
                    self._users[user_id] = replace(
                        user,
                        failed_login_count=new_count,
                        locked_until=locked_until,
                    )
                    self._record_attempt(
                        email=normalized_email,
                        succeeded=False,
                        attempted_at=now,
                        user_id=user_id,
                        ip=ip,
                        user_agent=user_agent,
                        reason="locked_out",
                    )
                    raise AccountLockedError(
                        user_id,
                        locked_until=locked_until,
                        retry_after_seconds=duration_seconds,
                    )
                self._users[user_id] = replace(
                    user,
                    failed_login_count=new_count,
                )
                self._record_attempt(
                    email=normalized_email,
                    succeeded=False,
                    attempted_at=now,
                    user_id=user_id,
                    ip=ip,
                    user_agent=user_agent,
                    reason="invalid_password",
                )
                raise InvalidCredentialsError(reason="invalid_password")
            if user.status is not UserStatus.ACTIVE:
                self._record_attempt(
                    email=normalized_email,
                    succeeded=False,
                    attempted_at=now,
                    user_id=user_id,
                    ip=ip,
                    user_agent=user_agent,
                    reason="account_disabled",
                )
                raise AccountDisabledError(user_id, status=user.status.value)
            mfa_verified = False
            if self.mfa.has_enabled(user_id):
                if mfa_code is None:
                    self._record_attempt(
                        email=normalized_email,
                        succeeded=False,
                        attempted_at=now,
                        user_id=user_id,
                        ip=ip,
                        user_agent=user_agent,
                        reason="mfa_required",
                    )
                    raise MfaRequiredError(user_id)
                try:
                    self.mfa.verify_code(user_id, mfa_code)
                except IdentityError:
                    self._record_attempt(
                        email=normalized_email,
                        succeeded=False,
                        attempted_at=now,
                        user_id=user_id,
                        ip=ip,
                        user_agent=user_agent,
                        reason="invalid_mfa",
                    )
                    raise
                mfa_verified = True
            current_hash = self._password_hashes[user_id]
            if self.password_hasher.needs_rehash(current_hash):
                upgraded = self.password_hasher.hash(password)
                self._password_hashes[user_id] = upgraded
                history = self._password_history.get(user_id, ())
                if self.password_policy.history_size > 0:
                    self._password_history[user_id] = update_password_history(
                        history[1:] if history else (),
                        upgraded,
                        size=self.password_policy.history_size,
                    )
            updated = replace(
                user,
                last_login_at=now,
                failed_login_count=0,
                locked_until=None,
            )
            self._users[user_id] = updated
            self._record_attempt(
                email=normalized_email,
                succeeded=True,
                attempted_at=now,
                user_id=user_id,
                ip=ip,
                user_agent=user_agent,
                reason="mfa" if mfa_verified else None,
            )
            session = (
                self.sessions.create_session(user_id, ip=ip, user_agent=user_agent)
                if create_session
                else None
            )
            return AuthenticationResult(updated, session, mfa_verified)

    def change_password(
        self,
        user_id: str,
        current_password: str,
        new_password: str,
        *,
        keep_session_id: str | None = None,
    ) -> User:
        """Change a password after current-password and history checks."""

        with self._lock:
            user = self._users.get(user_id)
            if user is None:
                raise UnknownUserError(user_id, operation="change_password")
            current_hash = self._password_hashes[user_id]
            if not self.password_hasher.verify(current_password, current_hash):
                raise InvalidCredentialsError(reason="invalid_current_password")
            violations = self.password_policy.validate(new_password)
            if violations:
                raise WeakPasswordError(violations)
            history_size = self.password_policy.history_size
            if history_size > 0:
                history = self._password_history.get(user_id, ())
                recent = list(history[:history_size])
                if current_hash not in recent:
                    recent.insert(0, current_hash)
                recent = recent[:history_size]
                if is_password_reused(new_password, recent, self.password_hasher):
                    raise WeakPasswordError(
                        [
                            PasswordViolation(
                                "password_reused",
                                "New password was used recently",
                            )
                        ]
                    )
            new_hash = self.password_hasher.hash(new_password)
            self._password_hashes[user_id] = new_hash
            history = self._password_history.get(user_id, ())
            self._password_history[user_id] = update_password_history(
                history,
                new_hash,
                size=history_size,
            )
            self.sessions.revoke_all_for_user(
                user_id,
                except_session_id=keep_session_id,
            )
            return user

    def disable_user(self, user_id: str) -> User:
        with self._lock:
            user = self._users.get(user_id)
            if user is None:
                raise UnknownUserError(user_id, operation="disable")
            updated = replace(user, status=UserStatus.DISABLED)
            self._users[user_id] = updated
            self.sessions.revoke_all_for_user(user_id)
            return updated

    def enable_user(self, user_id: str) -> User:
        with self._lock:
            user = self._users.get(user_id)
            if user is None:
                raise UnknownUserError(user_id, operation="enable")
            updated = replace(
                user,
                status=UserStatus.ACTIVE,
                failed_login_count=0,
                locked_until=None,
            )
            self._users[user_id] = updated
            return updated

    def get_user(self, user_id: str) -> User | None:
        with self._lock:
            return self._users.get(user_id)

    def get_user_by_email(self, email: str) -> User | None:
        normalized = normalize_email(email)
        with self._lock:
            user_id = self._users_by_email.get(normalized)
            return self._users.get(user_id) if user_id is not None else None

    def list_login_attempts(
        self,
        *,
        user_id: str | None = None,
        email: str | None = None,
        limit: int | None = None,
    ) -> list[LoginAttempt]:
        normalized = normalize_email(email) if email is not None else None
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 0
        ):
            raise IdentityValidationError(
                "limit must be a non-negative integer or None",
                details={"field": "limit"},
            )
        with self._lock:
            attempts = [
                attempt
                for attempt in self._login_attempts
                if (user_id is None or attempt.user_id == user_id)
                and (normalized is None or attempt.email == normalized)
            ]
            if limit is not None:
                attempts = attempts[-limit:] if limit > 0 else []
            return list(attempts)

    def export_state(self) -> dict[str, Any]:
        """Export JSON-serializable state containing hashes only."""

        with self._lock:
            user_ids = sorted(self._users)
            return {
                "schema_version": STATE_SCHEMA_VERSION,
                "users": [self._users[user_id].to_dict() for user_id in user_ids],
                "credentials": [
                    {
                        "user_id": user_id,
                        "password_hash": self._password_hashes[user_id],
                        "password_history": list(
                            self._password_history.get(user_id, ())
                        ),
                    }
                    for user_id in user_ids
                ],
                "sessions": self.sessions.export_state()["sessions"],
                "invitations": self.invitations.export_state()["invitations"],
                "mfa": self.mfa.export_state()["enrollments"],
                "login_attempts": [
                    attempt.to_dict() for attempt in self._login_attempts
                ],
            }

    def export_state_json(self) -> str:
        return json.dumps(self.export_state(), sort_keys=True)

    def import_state(
        self,
        state: Mapping[str, Any] | str | bytes | bytearray,
        *,
        replace: bool = True,
    ) -> None:
        """Validate and atomically import state produced by :meth:`export_state`."""

        parsed = decode_state(state)
        version = parsed.get("schema_version")
        if isinstance(version, bool) or not isinstance(version, int) or version != STATE_SCHEMA_VERSION:
            raise StateImportError("Unsupported identity state schema version", reason="unsupported_version", field="schema_version")
        with self._lock:
            imported_users, imported_by_email = parse_users(require_list(parsed, "users"))
            imported_hashes, imported_histories = parse_credentials(
                require_list(parsed, "credentials"), set(imported_users), self.password_hasher
            )
            existing_ids = set(self._users)
            allowed_users = (
                set(imported_users)
                if replace
                else existing_ids | set(imported_users)
            )
            imported_sessions = parse_sessions(require_list(parsed, "sessions"), allowed_users)
            imported_invitations = parse_invitations(require_list(parsed, "invitations"))
            imported_mfa = parse_mfa(require_list(parsed, "mfa"), allowed_users)
            imported_attempts = parse_login_attempts(
                require_list(parsed, "login_attempts"), allowed_users
            )
            if replace:
                final_users = imported_users
                final_by_email = imported_by_email
                final_hashes = imported_hashes
                final_histories = imported_histories
                final_sessions = imported_sessions
                final_invitations = imported_invitations
                final_mfa = imported_mfa
                final_attempts = imported_attempts
            else:
                for user_id, user in imported_users.items():
                    if user_id in self._users or user.email in self._users_by_email:
                        raise StateImportError(
                            "Imported user conflicts with existing state",
                            reason="duplicate_user",
                            field="users",
                        )
                for user_id in imported_hashes:
                    if user_id in self._password_hashes:
                        raise StateImportError(
                            "Imported credential conflicts with existing state",
                            reason="duplicate_credential",
                            field="credentials",
                        )
                existing_session_ids = {
                    session.id for session in self.sessions.list_sessions()
                }
                if any(session.id in existing_session_ids for session in imported_sessions):
                    raise StateImportError(
                        "Imported session conflicts with existing state",
                        reason="duplicate_session",
                        field="sessions",
                    )
                existing_invitations = self.invitations.list_invitations()
                existing_invitation_ids = {item.id for item in existing_invitations}
                existing_invitation_hashes = {
                    item.token_hash for item in existing_invitations
                }
                if any(
                    item.id in existing_invitation_ids
                    or item.token_hash in existing_invitation_hashes
                    for item in imported_invitations
                ):
                    raise StateImportError(
                        "Imported invitation conflicts with existing state",
                        reason="duplicate_invitation",
                        field="invitations",
                    )
                existing_enrollments = self.mfa.list_enrollments()
                existing_mfa = {
                    enrollment.user_id for enrollment in existing_enrollments
                }
                if any(item.user_id in existing_mfa for item in imported_mfa):
                    raise StateImportError(
                        "Imported MFA enrollment conflicts with existing state",
                        reason="duplicate_mfa_enrollment",
                        field="mfa",
                    )
                final_users = dict(self._users)
                final_users.update(imported_users)
                final_by_email = dict(self._users_by_email)
                final_by_email.update(imported_by_email)
                final_hashes = dict(self._password_hashes)
                final_hashes.update(imported_hashes)
                final_histories = dict(self._password_history)
                final_histories.update(imported_histories)
                final_sessions = self.sessions.list_sessions() + imported_sessions
                final_invitations = existing_invitations + imported_invitations
                final_mfa = existing_enrollments + imported_mfa
                final_attempts = list(self._login_attempts) + imported_attempts
            if any(user_id not in final_hashes for user_id in final_users):
                raise StateImportError(
                    "Every user requires a credential",
                    reason="missing_credential",
                    field="credentials",
                )
            self.sessions.replace_all(final_sessions)
            self.invitations.replace_all(final_invitations)
            self.mfa.replace_all(final_mfa)
            self._users = final_users
            self._users_by_email = final_by_email
            self._password_hashes = final_hashes
            self._password_history = final_histories
            self._login_attempts = final_attempts


__all__ = [
    "MAX_LOGIN_ATTEMPTS_RETAINED",
    "STATE_SCHEMA_VERSION",
    "AuthenticationResult",
    "IdentityService",
]
