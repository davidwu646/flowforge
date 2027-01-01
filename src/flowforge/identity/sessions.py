"""Session lifecycle management with sliding expiry and fingerprint binding."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from threading import RLock
from typing import Any

from ._validation import CONTROL_CHARACTERS, ensure_utc, utc_now
from .errors import (
    IdentityError,
    IdentityValidationError,
    SessionError,
    SessionExpiredError,
    SessionFingerprintMismatchError,
    SessionLimitError,
    SessionNotFoundError,
    SessionRevokedError,
    StateImportError,
)
from .models import (
    SESSION_ID_MAX_LENGTH,
    FingerprintPolicy,
    Session,
    coerce_fingerprint_policy,
)

DEFAULT_SESSION_TTL = timedelta(hours=12)
DEFAULT_ABSOLUTE_TTL = timedelta(days=30)
DEFAULT_MAX_SESSIONS_PER_USER = 10


@dataclass(frozen=True)
class FingerprintCheck:
    """Result of comparing a session fingerprint with request metadata."""

    mismatches: tuple[str, ...]
    action: FingerprintPolicy

    @property
    def matched(self) -> bool:
        return not self.mismatches

    @property
    def rejected(self) -> bool:
        return self.action is FingerprintPolicy.REJECT and bool(self.mismatches)


def _validate_session_id(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise IdentityValidationError(
            f"{field_name} must be a string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if not value or value != value.strip():
        raise IdentityValidationError(
            f"{field_name} must be non-empty without surrounding whitespace",
            details={"field": field_name},
        )
    if len(value) > SESSION_ID_MAX_LENGTH:
        raise IdentityValidationError(
            f"{field_name} exceeds {SESSION_ID_MAX_LENGTH} characters",
            details={"field": field_name, "max_length": SESSION_ID_MAX_LENGTH},
        )
    if any(char in CONTROL_CHARACTERS for char in value):
        raise IdentityValidationError(
            f"{field_name} must not contain control characters",
            details={"field": field_name},
        )
    return value


class SessionManager:
    """In-memory session manager with injectable clock and id factory."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        token_factory: Callable[[], str] | None = None,
        session_ttl: timedelta = DEFAULT_SESSION_TTL,
        absolute_ttl: timedelta = DEFAULT_ABSOLUTE_TTL,
        max_sessions_per_user: int = DEFAULT_MAX_SESSIONS_PER_USER,
        evict_oldest: bool = True,
        fingerprint_policy: FingerprintPolicy | str = FingerprintPolicy.WARN,
    ) -> None:
        if clock is not None and not callable(clock):
            raise IdentityValidationError(
                "clock must be callable",
                details={"field": "clock"},
            )
        if token_factory is not None and not callable(token_factory):
            raise IdentityValidationError(
                "token_factory must be callable",
                details={"field": "token_factory"},
            )
        if not isinstance(session_ttl, timedelta) or session_ttl <= timedelta(0):
            raise IdentityValidationError(
                "session_ttl must be a positive timedelta",
                details={"field": "session_ttl"},
            )
        if not isinstance(absolute_ttl, timedelta) or absolute_ttl <= timedelta(0):
            raise IdentityValidationError(
                "absolute_ttl must be a positive timedelta",
                details={"field": "absolute_ttl"},
            )
        if absolute_ttl < session_ttl:
            raise IdentityValidationError(
                "absolute_ttl must be greater than or equal to session_ttl",
                details={"field": "absolute_ttl"},
            )
        if (
            isinstance(max_sessions_per_user, bool)
            or not isinstance(max_sessions_per_user, int)
            or max_sessions_per_user < 0
        ):
            raise IdentityValidationError(
                "max_sessions_per_user must be a non-negative integer",
                details={"field": "max_sessions_per_user"},
            )
        if not isinstance(evict_oldest, bool):
            raise IdentityValidationError(
                "evict_oldest must be a boolean",
                details={"field": "evict_oldest"},
            )
        self._clock = clock
        self._token_factory = token_factory
        self.session_ttl = session_ttl
        self.absolute_ttl = absolute_ttl
        self.max_sessions_per_user = max_sessions_per_user
        self.evict_oldest = evict_oldest
        self.fingerprint_policy = coerce_fingerprint_policy(fingerprint_policy)
        self._sessions: dict[str, Session] = {}
        self._lock = RLock()

    def _now(self) -> datetime:
        raw = self._clock() if self._clock is not None else utc_now()
        return ensure_utc(raw, field_name="clock")

    def _allocate_id(self) -> str:
        for _ in range(10):
            raw = (
                self._token_factory()
                if self._token_factory is not None
                else secrets.token_urlsafe(32)
            )
            candidate = _validate_session_id(raw, field_name="session_id")
            if candidate not in self._sessions:
                return candidate
        raise SessionError(
            "Unable to allocate a unique session identifier",
            details={"reason": "session_id_collision"},
        )

    def _require(self, session_id: str) -> Session:
        validated = _validate_session_id(session_id, field_name="session_id")
        session = self._sessions.get(validated)
        if session is None:
            raise SessionNotFoundError(validated)
        return session

    def create_session(
        self,
        user_id: str,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> Session:
        """Create a session, enforcing the per-user concurrent limit."""

        now = self._now()
        with self._lock:
            active = sorted(
                (
                    session
                    for session in self._sessions.values()
                    if session.user_id == user_id and session.is_active(now)
                ),
                key=lambda session: (session.created_at, session.id),
            )
            if (
                self.max_sessions_per_user > 0
                and len(active) >= self.max_sessions_per_user
            ):
                if not self.evict_oldest:
                    raise SessionLimitError(
                        user_id,
                        limit=self.max_sessions_per_user,
                        active_count=len(active),
                    )
                to_evict = len(active) - self.max_sessions_per_user + 1
                for oldest in active[:to_evict]:
                    self._sessions[oldest.id] = replace(oldest, revoked=True)
            session_id = self._allocate_id()
            absolute_expires_at = now + self.absolute_ttl
            expires_at = min(now + self.session_ttl, absolute_expires_at)
            session = Session(
                id=session_id,
                user_id=user_id,
                created_at=now,
                expires_at=expires_at,
                last_seen_at=now,
                ip=ip,
                user_agent=user_agent,
                revoked=False,
                absolute_expires_at=absolute_expires_at,
            )
            self._sessions[session.id] = session
            return session

    def check_fingerprint(
        self,
        session: Session,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> FingerprintCheck:
        """Compare request metadata with the session fingerprint."""

        mismatches: list[str] = []
        if session.ip is not None and ip is not None and session.ip != ip:
            mismatches.append("ip")
        if (
            session.user_agent is not None
            and user_agent is not None
            and session.user_agent != user_agent
        ):
            mismatches.append("user_agent")
        result = FingerprintCheck(tuple(mismatches), self.fingerprint_policy)
        if result.rejected:
            raise SessionFingerprintMismatchError(
                session.id,
                mismatches,
                policy=self.fingerprint_policy.value,
            )
        return result

    def touch(
        self,
        session_id: str,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> Session:
        """Refresh a session's sliding expiry within its absolute cap."""

        now = self._now()
        with self._lock:
            session = self._require(session_id)
            if session.revoked:
                raise SessionRevokedError(session.id)
            if (
                session.absolute_expires_at is not None
                and now >= session.absolute_expires_at
            ):
                raise SessionExpiredError(
                    session.id,
                    expired_at=session.absolute_expires_at,
                    reason="absolute_expiry",
                )
            if now >= session.expires_at:
                raise SessionExpiredError(
                    session.id,
                    expired_at=session.expires_at,
                    reason="idle_timeout",
                )
            self.check_fingerprint(session, ip=ip, user_agent=user_agent)
            absolute = session.absolute_expires_at or (now + self.absolute_ttl)
            new_expiry = min(now + self.session_ttl, absolute)
            updated = replace(
                session,
                expires_at=new_expiry,
                last_seen_at=now,
            )
            self._sessions[updated.id] = updated
            return updated

    def refresh(
        self,
        session_id: str,
        *,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> Session:
        """Alias for :meth:`touch`."""

        return self.touch(session_id, ip=ip, user_agent=user_agent)

    def get(self, session_id: str) -> Session | None:
        with self._lock:
            return self._sessions.get(session_id)

    def is_active(self, session_id: str, *, now: datetime | None = None) -> bool:
        current = ensure_utc(now if now is not None else self._now(), field_name="now")
        with self._lock:
            session = self._sessions.get(session_id)
            return session is not None and session.is_active(current)

    def revoke(self, session_id: str) -> Session:
        """Revoke a session idempotently."""

        with self._lock:
            session = self._require(session_id)
            if session.revoked:
                return session
            updated = replace(session, revoked=True)
            self._sessions[updated.id] = updated
            return updated

    def revoke_all_for_user(
        self,
        user_id: str,
        *,
        except_session_id: str | None = None,
    ) -> int:
        """Revoke all sessions for *user_id*, optionally sparing one."""

        revoked = 0
        with self._lock:
            for session_id, session in list(self._sessions.items()):
                if session.user_id != user_id or session.revoked:
                    continue
                if except_session_id is not None and session_id == except_session_id:
                    continue
                self._sessions[session_id] = replace(session, revoked=True)
                revoked += 1
        return revoked

    def list_active_sessions(
        self,
        user_id: str,
        *,
        now: datetime | None = None,
    ) -> list[Session]:
        current = ensure_utc(now if now is not None else self._now(), field_name="now")
        with self._lock:
            return sorted(
                (
                    session
                    for session in self._sessions.values()
                    if session.user_id == user_id and session.is_active(current)
                ),
                key=lambda session: (session.created_at, session.id),
            )

    def count_active(self, user_id: str, *, now: datetime | None = None) -> int:
        return len(self.list_active_sessions(user_id, now=now))

    def prune_expired(self, *, now: datetime | None = None) -> list[Session]:
        """Remove expired or revoked sessions and return them."""

        current = ensure_utc(now if now is not None else self._now(), field_name="now")
        removed: list[Session] = []
        with self._lock:
            for session_id, session in list(self._sessions.items()):
                if not session.is_active(current):
                    removed.append(session)
                    del self._sessions[session_id]
        return sorted(removed, key=lambda session: session.id)

    def list_sessions(self, user_id: str | None = None) -> list[Session]:
        with self._lock:
            return sorted(
                (
                    session
                    for session in self._sessions.values()
                    if user_id is None or session.user_id == user_id
                ),
                key=lambda session: (session.created_at, session.id),
            )

    def export_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "sessions": [
                    session.to_dict()
                    for session in sorted(self._sessions.values(), key=lambda item: item.id)
                ]
            }

    def replace_all(self, sessions: Sequence[Session]) -> None:
        """Atomically replace the session store after validating uniqueness."""

        replacement: dict[str, Session] = {}
        for session in sessions:
            if not isinstance(session, Session):
                raise StateImportError(
                    "sessions must contain Session records",
                    reason="invalid_session",
                    field="sessions",
                )
            if session.id in replacement:
                raise StateImportError(
                    "Duplicate session id in import",
                    reason="duplicate_session",
                    field="sessions",
                )
            replacement[session.id] = session
        with self._lock:
            self._sessions = replacement

    def import_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping) or not isinstance(state.get("sessions"), list):
            raise StateImportError(
                "Session state must contain a sessions list",
                reason="invalid_state",
                field="sessions",
            )
        try:
            sessions = [Session.from_dict(item) for item in state["sessions"]]
        except (IdentityError, ValueError, TypeError, KeyError) as exc:
            raise StateImportError(
                "Session state failed validation",
                reason="invalid_session",
                field="sessions",
            ) from exc
        self.replace_all(sessions)


__all__ = [
    "DEFAULT_ABSOLUTE_TTL",
    "DEFAULT_MAX_SESSIONS_PER_USER",
    "DEFAULT_SESSION_TTL",
    "FingerprintCheck",
    "SessionManager",
]
