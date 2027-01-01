"""Invitation issuance, single-use acceptance, resend rotation, and expiry."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from threading import RLock
from typing import Any

from ._validation import CONTROL_CHARACTERS, ensure_utc, utc_now
from .errors import (
    IdentityError,
    IdentityValidationError,
    InvitationAlreadyAcceptedError,
    InvitationEmailMismatchError,
    InvitationError,
    InvitationExpiredError,
    InvitationNotFoundError,
    InvitationResendCooldownError,
    InvitationResendLimitError,
    InvitationRevokedError,
    StateImportError,
)
from .models import (
    Invitation,
    InvitationStatus,
    IssuedInvitation,
    normalize_email,
    validate_identifier,
)

DEFAULT_INVITATION_TTL = timedelta(days=7)
DEFAULT_MAX_RESENDS = 5
DEFAULT_RESEND_COOLDOWN = timedelta(minutes=5)


def hash_invitation_token(token: str) -> str:
    """Return the SHA-256 hex digest stored for an invitation token."""

    if not isinstance(token, str) or not token:
        raise IdentityValidationError(
            "invitation token must be a non-empty string",
            details={"field": "token"},
        )
    if any(char in CONTROL_CHARACTERS for char in token):
        raise IdentityValidationError(
            "invitation token must not contain control characters",
            details={"field": "token"},
        )
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class InvitationService:
    """In-memory invitation service that stores only token hashes."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        token_factory: Callable[[], str] | None = None,
        id_factory: Callable[[], str] | None = None,
        invitation_ttl: timedelta = DEFAULT_INVITATION_TTL,
        max_resends: int = DEFAULT_MAX_RESENDS,
        resend_cooldown: timedelta = DEFAULT_RESEND_COOLDOWN,
    ) -> None:
        if clock is not None and not callable(clock):
            raise IdentityValidationError("clock must be callable", details={"field": "clock"})
        if token_factory is not None and not callable(token_factory):
            raise IdentityValidationError(
                "token_factory must be callable",
                details={"field": "token_factory"},
            )
        if id_factory is not None and not callable(id_factory):
            raise IdentityValidationError(
                "id_factory must be callable",
                details={"field": "id_factory"},
            )
        if not isinstance(invitation_ttl, timedelta) or invitation_ttl <= timedelta(0):
            raise IdentityValidationError(
                "invitation_ttl must be a positive timedelta",
                details={"field": "invitation_ttl"},
            )
        if (
            isinstance(max_resends, bool)
            or not isinstance(max_resends, int)
            or max_resends < 0
        ):
            raise IdentityValidationError(
                "max_resends must be a non-negative integer",
                details={"field": "max_resends"},
            )
        if not isinstance(resend_cooldown, timedelta) or resend_cooldown < timedelta(0):
            raise IdentityValidationError(
                "resend_cooldown must be a non-negative timedelta",
                details={"field": "resend_cooldown"},
            )
        self._clock = clock
        self._token_factory = token_factory
        self._id_factory = id_factory
        self.invitation_ttl = invitation_ttl
        self.max_resends = max_resends
        self.resend_cooldown = resend_cooldown
        self._invitations: dict[str, Invitation] = {}
        self._hash_index: dict[str, str] = {}
        self._lock = RLock()

    def _now(self) -> datetime:
        raw = self._clock() if self._clock is not None else utc_now()
        return ensure_utc(raw, field_name="clock")

    def _validate_token_text(self, token: object) -> str:
        if not isinstance(token, str) or not token:
            raise IdentityValidationError(
                "invitation token must be a non-empty string",
                details={"field": "token"},
            )
        if len(token) > 512:
            raise IdentityValidationError(
                "invitation token exceeds 512 characters",
                details={"field": "token"},
            )
        if any(char in CONTROL_CHARACTERS for char in token):
            raise IdentityValidationError(
                "invitation token must not contain control characters",
                details={"field": "token"},
            )
        return token

    def _allocate_token(self, *, exclude_id: str | None = None) -> tuple[str, str]:
        for _ in range(10):
            raw = (
                self._token_factory()
                if self._token_factory is not None
                else secrets.token_urlsafe(32)
            )
            token = self._validate_token_text(raw)
            token_hash = hash_invitation_token(token)
            owner = self._hash_index.get(token_hash)
            if owner is None or owner == exclude_id:
                if exclude_id is not None:
                    current = self._invitations.get(exclude_id)
                    if current is not None and hmac.compare_digest(
                        current.token_hash, token_hash
                    ):
                        continue
                return token, token_hash
        raise InvitationError(
            "Unable to allocate a unique invitation token",
            details={"reason": "token_collision"},
        )

    def _allocate_id(self) -> str:
        for _ in range(10):
            raw = (
                self._id_factory()
                if self._id_factory is not None
                else f"inv_{secrets.token_hex(12)}"
            )
            candidate = validate_identifier(raw, field_name="invitation_id")
            if candidate not in self._invitations:
                return candidate
        raise InvitationError(
            "Unable to allocate a unique invitation id",
            details={"reason": "invitation_id_collision"},
        )

    def _require_id(self, invitation_id: str) -> Invitation:
        validated = validate_identifier(invitation_id, field_name="invitation_id")
        invitation = self._invitations.get(validated)
        if invitation is None:
            raise InvitationNotFoundError(validated)
        return invitation

    def _find_by_token(self, token: str) -> Invitation:
        validated = self._validate_token_text(token)
        candidate_hash = hash_invitation_token(validated)
        invitation_id = self._hash_index.get(candidate_hash)
        if invitation_id is None:
            raise InvitationNotFoundError(None, reason="unknown_token")
        invitation = self._invitations[invitation_id]
        if not hmac.compare_digest(invitation.token_hash, candidate_hash):
            raise InvitationNotFoundError(None, reason="token_mismatch")
        return invitation

    def _store(self, invitation: Invitation) -> None:
        previous = self._invitations.get(invitation.id)
        if previous is not None and previous.token_hash != invitation.token_hash:
            self._hash_index.pop(previous.token_hash, None)
        self._invitations[invitation.id] = invitation
        self._hash_index[invitation.token_hash] = invitation.id

    def create_invitation(
        self,
        email: str,
        tenant_id: str,
        role: str,
        invited_by: str,
        *,
        ttl: timedelta | None = None,
    ) -> IssuedInvitation:
        """Create an invitation and return the raw token exactly once."""

        normalized_email = normalize_email(email)
        tenant = validate_identifier(tenant_id, field_name="tenant_id")
        role_value = validate_identifier(role, field_name="role")
        inviter = validate_identifier(invited_by, field_name="invited_by")
        lifetime = self.invitation_ttl if ttl is None else ttl
        if not isinstance(lifetime, timedelta) or lifetime <= timedelta(0):
            raise IdentityValidationError(
                "ttl must be a positive timedelta",
                details={"field": "ttl"},
            )
        now = self._now()
        with self._lock:
            raw_token, token_hash = self._allocate_token()
            invitation_id = self._allocate_id()
            invitation = Invitation(
                id=invitation_id,
                email=normalized_email,
                tenant_id=tenant,
                role=role_value,
                token_hash=token_hash,
                invited_by=inviter,
                created_at=now,
                expires_at=now + lifetime,
                accepted_at=None,
                status=InvitationStatus.PENDING,
                resend_count=0,
                last_resent_at=None,
            )
            self._store(invitation)
            return IssuedInvitation(invitation, raw_token)

    def accept(self, token: str, *, email: str | None = None) -> Invitation:
        """Accept an invitation once, enforcing expiry and email match."""

        now = self._now()
        with self._lock:
            invitation = self._find_by_token(token)
            if invitation.status is InvitationStatus.REVOKED:
                raise InvitationRevokedError(invitation.id)
            if invitation.status is InvitationStatus.ACCEPTED or invitation.accepted_at:
                raise InvitationAlreadyAcceptedError(
                    invitation.id,
                    accepted_at=invitation.accepted_at,
                )
            if invitation.status is InvitationStatus.EXPIRED or now >= invitation.expires_at:
                if invitation.status is InvitationStatus.PENDING:
                    self._store(
                        replace(invitation, status=InvitationStatus.EXPIRED)
                    )
                raise InvitationExpiredError(
                    invitation.id,
                    expired_at=invitation.expires_at,
                )
            if email is not None:
                provided = normalize_email(email)
                if provided != invitation.email:
                    raise InvitationEmailMismatchError(
                        invitation.id,
                        provided_email=provided,
                        expected_email=invitation.email,
                    )
            accepted = replace(
                invitation,
                status=InvitationStatus.ACCEPTED,
                accepted_at=now,
            )
            self._store(accepted)
            return accepted

    def revoke(self, invitation_id: str) -> Invitation:
        """Revoke a pending invitation idempotently."""

        now = self._now()
        with self._lock:
            invitation = self._require_id(invitation_id)
            if invitation.status is InvitationStatus.ACCEPTED:
                raise InvitationAlreadyAcceptedError(
                    invitation.id,
                    accepted_at=invitation.accepted_at,
                )
            if invitation.status is InvitationStatus.REVOKED:
                return invitation
            if invitation.status is InvitationStatus.EXPIRED or now >= invitation.expires_at:
                if invitation.status is InvitationStatus.PENDING:
                    self._store(replace(invitation, status=InvitationStatus.EXPIRED))
                raise InvitationExpiredError(
                    invitation.id,
                    expired_at=invitation.expires_at,
                )
            revoked = replace(invitation, status=InvitationStatus.REVOKED)
            self._store(revoked)
            return revoked

    def resend(self, invitation_id: str) -> IssuedInvitation:
        """Rotate the token, extend expiry, and rate-limit resends."""

        now = self._now()
        with self._lock:
            invitation = self._require_id(invitation_id)
            if invitation.status is InvitationStatus.REVOKED:
                raise InvitationRevokedError(invitation.id)
            if invitation.status is InvitationStatus.ACCEPTED:
                raise InvitationAlreadyAcceptedError(
                    invitation.id,
                    accepted_at=invitation.accepted_at,
                )
            if invitation.status is InvitationStatus.EXPIRED or now >= invitation.expires_at:
                if invitation.status is InvitationStatus.PENDING:
                    self._store(replace(invitation, status=InvitationStatus.EXPIRED))
                raise InvitationExpiredError(
                    invitation.id,
                    expired_at=invitation.expires_at,
                )
            if invitation.resend_count >= self.max_resends:
                raise InvitationResendLimitError(
                    invitation.id,
                    max_resends=self.max_resends,
                    resend_count=invitation.resend_count,
                )
            last_send = invitation.last_resent_at or invitation.created_at
            if self.resend_cooldown > timedelta(0):
                elapsed = now - last_send
                if elapsed < self.resend_cooldown:
                    retry_after = (self.resend_cooldown - elapsed).total_seconds()
                    raise InvitationResendCooldownError(
                        invitation.id,
                        retry_after_seconds=retry_after,
                    )
            raw_token, token_hash = self._allocate_token(exclude_id=invitation.id)
            updated = replace(
                invitation,
                token_hash=token_hash,
                expires_at=max(
                    invitation.expires_at,
                    now + self.invitation_ttl,
                ),
                resend_count=invitation.resend_count + 1,
                last_resent_at=now,
                status=InvitationStatus.PENDING,
            )
            self._store(updated)
            return IssuedInvitation(updated, raw_token)

    def get(self, invitation_id: str) -> Invitation | None:
        with self._lock:
            return self._invitations.get(invitation_id)

    def list_pending(
        self,
        tenant_id: str,
        *,
        now: datetime | None = None,
    ) -> list[Invitation]:
        tenant = validate_identifier(tenant_id, field_name="tenant_id")
        current = ensure_utc(now if now is not None else self._now(), field_name="now")
        with self._lock:
            return sorted(
                (
                    invitation
                    for invitation in self._invitations.values()
                    if invitation.tenant_id == tenant and invitation.is_pending(current)
                ),
                key=lambda invitation: (invitation.created_at, invitation.id),
            )

    def list_invitations(self, tenant_id: str | None = None) -> list[Invitation]:
        with self._lock:
            return sorted(
                (
                    invitation
                    for invitation in self._invitations.values()
                    if tenant_id is None or invitation.tenant_id == tenant_id
                ),
                key=lambda invitation: (invitation.created_at, invitation.id),
            )

    def sweep_expired(self, *, now: datetime | None = None) -> list[Invitation]:
        """Mark pending invitations past expiry as expired."""

        current = ensure_utc(now if now is not None else self._now(), field_name="now")
        expired: list[Invitation] = []
        with self._lock:
            for invitation in list(self._invitations.values()):
                if (
                    invitation.status is InvitationStatus.PENDING
                    and current >= invitation.expires_at
                ):
                    updated = replace(invitation, status=InvitationStatus.EXPIRED)
                    self._store(updated)
                    expired.append(updated)
        return sorted(expired, key=lambda invitation: invitation.id)

    def export_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "invitations": [
                    invitation.to_dict()
                    for invitation in sorted(
                        self._invitations.values(), key=lambda item: item.id
                    )
                ]
            }

    def replace_all(self, invitations: Sequence[Invitation]) -> None:
        replacement: dict[str, Invitation] = {}
        hashes: dict[str, str] = {}
        for invitation in invitations:
            if not isinstance(invitation, Invitation):
                raise StateImportError(
                    "invitations must contain Invitation records",
                    reason="invalid_invitation",
                    field="invitations",
                )
            if invitation.id in replacement:
                raise StateImportError(
                    "Duplicate invitation id in import",
                    reason="duplicate_invitation",
                    field="invitations",
                )
            if invitation.token_hash in hashes:
                raise StateImportError(
                    "Duplicate invitation token hash in import",
                    reason="duplicate_invitation_token",
                    field="invitations",
                )
            replacement[invitation.id] = invitation
            hashes[invitation.token_hash] = invitation.id
        with self._lock:
            self._invitations = replacement
            self._hash_index = hashes

    def import_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping) or not isinstance(
            state.get("invitations"), list
        ):
            raise StateImportError(
                "Invitation state must contain an invitations list",
                reason="invalid_state",
                field="invitations",
            )
        try:
            invitations = [Invitation.from_dict(item) for item in state["invitations"]]
        except (IdentityError, ValueError, TypeError, KeyError) as exc:
            raise StateImportError(
                "Invitation state failed validation",
                reason="invalid_invitation",
                field="invitations",
            ) from exc
        self.replace_all(invitations)


__all__ = [
    "DEFAULT_INVITATION_TTL",
    "DEFAULT_MAX_RESENDS",
    "DEFAULT_RESEND_COOLDOWN",
    "InvitationService",
    "hash_invitation_token",
]
