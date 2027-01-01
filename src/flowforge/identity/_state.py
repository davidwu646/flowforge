"""Validation helpers for JSON identity state import/export."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .errors import IdentityError, IdentityValidationError, StateImportError
from .mfa import MfaEnrollment
from .models import Invitation, LoginAttempt, Session, User
from .passwords import PasswordHasher


def decode_state(state: Mapping[str, Any] | str | bytes | bytearray) -> Mapping[str, Any]:
    if isinstance(state, (str, bytes, bytearray)):
        try:
            decoded = state.decode("utf-8") if isinstance(state, (bytes, bytearray)) else state
            parsed: Any = json.loads(decoded)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateImportError("Identity state is not valid JSON", reason="invalid_json") from exc
    elif isinstance(state, Mapping):
        parsed = state
    else:
        raise StateImportError("Identity state must be a mapping or JSON document", reason="invalid_type")
    if not isinstance(parsed, Mapping):
        raise StateImportError("Identity state must be a mapping", reason="invalid_type")
    return parsed


def require_list(data: Mapping[str, Any], key: str) -> list[Any]:
    value = data.get(key)
    if not isinstance(value, list):
        raise StateImportError(f"Identity state field {key!r} must be a list", reason="invalid_field", field=key)
    return value


def parse_users(raw: list[Any]) -> tuple[dict[str, User], dict[str, str]]:
    users: dict[str, User] = {}
    by_email: dict[str, str] = {}
    for item in raw:
        try:
            user = User.from_dict(item)
        except (IdentityError, ValueError, TypeError, KeyError) as exc:
            raise StateImportError("Identity state contains an invalid user", reason="invalid_user", field="users") from exc
        if user.id in users or user.email in by_email:
            raise StateImportError("Identity state contains a duplicate user", reason="duplicate_user", field="users")
        users[user.id] = user
        by_email[user.email] = user.id
    return users, by_email


def parse_credentials(
    raw: list[Any],
    user_ids: set[str],
    hasher: PasswordHasher,
) -> tuple[dict[str, str], dict[str, tuple[str, ...]]]:
    hashes: dict[str, str] = {}
    histories: dict[str, tuple[str, ...]] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            raise StateImportError("Credential entries must be mappings", reason="invalid_credential", field="credentials")
        user_id = item.get("user_id")
        password_hash = item.get("password_hash")
        history_raw = item.get("password_history", [])
        if not isinstance(user_id, str) or user_id not in user_ids:
            raise StateImportError("Credential references an unknown user", reason="unknown_credential_user", field="credentials")
        if user_id in hashes:
            raise StateImportError("Duplicate credential for user", reason="duplicate_credential", field="credentials")
        if not isinstance(password_hash, str):
            raise StateImportError("password_hash must be a string", reason="invalid_password_hash", field="credentials")
        try:
            hasher.parse(password_hash)
        except IdentityValidationError as exc:
            raise StateImportError("Invalid password hash in import", reason="invalid_password_hash", field="credentials") from exc
        if not isinstance(history_raw, list) or any(not isinstance(entry, str) for entry in history_raw):
            raise StateImportError("password_history must be a list of hashes", reason="invalid_password_history", field="credentials")
        for entry in history_raw:
            try:
                hasher.parse(entry)
            except IdentityValidationError as exc:
                raise StateImportError("Invalid password history hash in import", reason="invalid_password_history", field="credentials") from exc
        hashes[user_id] = password_hash
        histories[user_id] = tuple(history_raw)
    if user_ids - set(hashes):
        raise StateImportError("Every imported user requires a credential", reason="missing_credential", field="credentials")
    return hashes, histories


def parse_sessions(raw: list[Any], allowed_users: set[str]) -> list[Session]:
    sessions: list[Session] = []
    seen: set[str] = set()
    for item in raw:
        try:
            session = Session.from_dict(item)
        except (IdentityError, ValueError, TypeError, KeyError) as exc:
            raise StateImportError("Identity state contains an invalid session", reason="invalid_session", field="sessions") from exc
        if session.id in seen:
            raise StateImportError("Duplicate session id in import", reason="duplicate_session", field="sessions")
        if session.user_id not in allowed_users:
            raise StateImportError("Session references an unknown user", reason="unknown_session_user", field="sessions")
        seen.add(session.id)
        sessions.append(session)
    return sessions


def parse_invitations(raw: list[Any]) -> list[Invitation]:
    invitations: list[Invitation] = []
    seen_ids: set[str] = set()
    seen_hashes: set[str] = set()
    for item in raw:
        try:
            invitation = Invitation.from_dict(item)
        except (IdentityError, ValueError, TypeError, KeyError) as exc:
            raise StateImportError("Identity state contains an invalid invitation", reason="invalid_invitation", field="invitations") from exc
        if invitation.id in seen_ids or invitation.token_hash in seen_hashes:
            raise StateImportError("Duplicate invitation in import", reason="duplicate_invitation", field="invitations")
        seen_ids.add(invitation.id)
        seen_hashes.add(invitation.token_hash)
        invitations.append(invitation)
    return invitations


def parse_mfa(raw: list[Any], allowed_users: set[str]) -> list[MfaEnrollment]:
    enrollments: list[MfaEnrollment] = []
    seen: set[str] = set()
    for item in raw:
        try:
            enrollment = MfaEnrollment.from_dict(item)
        except (IdentityError, ValueError, TypeError, KeyError) as exc:
            raise StateImportError("Identity state contains an invalid MFA enrollment", reason="invalid_mfa_enrollment", field="mfa") from exc
        if enrollment.user_id in seen:
            raise StateImportError("Duplicate MFA enrollment in import", reason="duplicate_mfa_enrollment", field="mfa")
        if enrollment.user_id not in allowed_users:
            raise StateImportError("MFA enrollment references an unknown user", reason="unknown_mfa_user", field="mfa")
        seen.add(enrollment.user_id)
        enrollments.append(enrollment)
    return enrollments


def parse_login_attempts(raw: list[Any], allowed_users: set[str]) -> list[LoginAttempt]:
    attempts: list[LoginAttempt] = []
    for item in raw:
        try:
            attempt = LoginAttempt.from_dict(item)
        except (IdentityError, ValueError, TypeError, KeyError) as exc:
            raise StateImportError("Identity state contains an invalid login attempt", reason="invalid_login_attempt", field="login_attempts") from exc
        if attempt.user_id is not None and attempt.user_id not in allowed_users:
            raise StateImportError("Login attempt references an unknown user", reason="unknown_attempt_user", field="login_attempts")
        attempts.append(attempt)
    return attempts


__all__ = [
    "decode_state",
    "parse_credentials",
    "parse_invitations",
    "parse_login_attempts",
    "parse_mfa",
    "parse_sessions",
    "parse_users",
    "require_list",
]
