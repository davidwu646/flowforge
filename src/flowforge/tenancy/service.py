"""Workspace lifecycle, membership authorization, invitations, and quotas."""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Protocol

from .errors import (
    AlreadyMemberError,
    InvitationAlreadyAcceptedError,
    InvitationExpiredError,
    InvitationNotFoundError,
    InvitationPrincipalMismatchError,
    InvitationRevokedError,
    LastOwnerError,
    MembershipNotFoundError,
    PendingInvitationError,
    PermissionDeniedError,
    TenancyError,
    TenancyValidationError,
    WorkspaceConflictError,
    WorkspaceNotFoundError,
    WorkspaceSlugConflictError,
)
from .guard import GuardedRunRepository, GuardedWorkflowRepository, RepositoryIsolationGuard
from .models import (
    Invitation,
    InvitationStatus,
    IssuedInvitation,
    Membership,
    Permission,
    Role,
    Workspace,
    WorkspaceQuota,
    coerce_permission,
    coerce_role,
    ensure_utc,
    hash_invitation_token,
    slugify_workspace_name,
    validate_display_name,
    validate_identifier,
    validate_invitation_token,
    validate_slug,
    validate_workspace_id,
)

DEFAULT_INVITATION_TTL = timedelta(days=7)
MAX_INVITATION_TTL = timedelta(days=30)
_MAX_AUTO_SLUG_ATTEMPTS = 1_000


class TenancyStore(Protocol):
    """Persistence port for workspaces, memberships, invitations, and quotas."""

    def save_workspace(self, workspace: Workspace) -> None: ...

    def get_workspace(self, workspace_id: str) -> Workspace | None: ...

    def list_workspaces(self) -> list[Workspace]: ...

    def save_membership(self, membership: Membership) -> None: ...

    def get_membership(
        self,
        workspace_id: str,
        principal_id: str,
    ) -> Membership | None: ...

    def delete_membership(self, workspace_id: str, principal_id: str) -> bool: ...

    def list_memberships(
        self,
        *,
        workspace_id: str | None = None,
        principal_id: str | None = None,
    ) -> list[Membership]: ...

    def save_invitation(self, invitation: Invitation) -> None: ...

    def get_invitation(self, invitation_id: str) -> Invitation | None: ...

    def get_invitation_by_token_hash(self, token_hash: str) -> Invitation | None: ...

    def list_invitations(self, workspace_id: str) -> list[Invitation]: ...

    def save_quota(self, quota: WorkspaceQuota) -> None: ...

    def get_quota(self, workspace_id: str) -> WorkspaceQuota | None: ...


class InMemoryTenancyStore:
    """In-memory tenancy store intended for use with ``TenancyService``."""

    def __init__(self) -> None:
        self._workspaces: dict[str, Workspace] = {}
        self._memberships: dict[tuple[str, str], Membership] = {}
        self._invitations: dict[str, Invitation] = {}
        self._invitations_by_hash: dict[str, str] = {}
        self._quotas: dict[str, WorkspaceQuota] = {}

    def save_workspace(self, workspace: Workspace) -> None:
        self._workspaces[workspace.workspace_id] = workspace

    def get_workspace(self, workspace_id: str) -> Workspace | None:
        return self._workspaces.get(workspace_id)

    def list_workspaces(self) -> list[Workspace]:
        return sorted(self._workspaces.values(), key=lambda workspace: workspace.workspace_id)

    def save_membership(self, membership: Membership) -> None:
        self._memberships[(membership.workspace_id, membership.principal_id)] = membership

    def get_membership(
        self,
        workspace_id: str,
        principal_id: str,
    ) -> Membership | None:
        return self._memberships.get((workspace_id, principal_id))

    def delete_membership(self, workspace_id: str, principal_id: str) -> bool:
        return self._memberships.pop((workspace_id, principal_id), None) is not None

    def list_memberships(
        self,
        *,
        workspace_id: str | None = None,
        principal_id: str | None = None,
    ) -> list[Membership]:
        values = self._memberships.values()
        filtered = [
            membership
            for membership in values
            if (workspace_id is None or membership.workspace_id == workspace_id)
            and (principal_id is None or membership.principal_id == principal_id)
        ]
        return sorted(
            filtered,
            key=lambda membership: (membership.workspace_id, membership.principal_id),
        )

    def save_invitation(self, invitation: Invitation) -> None:
        existing = self._invitations.get(invitation.invitation_id)
        if existing is not None and existing.token_hash != invitation.token_hash:
            raise TenancyValidationError(
                "invitation token hash cannot be changed after creation",
                details={"field": "token_hash"},
            )
        hashed_id = self._invitations_by_hash.get(invitation.token_hash)
        if hashed_id is not None and hashed_id != invitation.invitation_id:
            raise TenancyValidationError(
                "invitation token hash is already registered",
                details={"field": "token_hash"},
            )
        self._invitations[invitation.invitation_id] = invitation
        self._invitations_by_hash[invitation.token_hash] = invitation.invitation_id

    def get_invitation(self, invitation_id: str) -> Invitation | None:
        return self._invitations.get(invitation_id)

    def get_invitation_by_token_hash(self, token_hash: str) -> Invitation | None:
        invitation_id = self._invitations_by_hash.get(token_hash)
        return self._invitations.get(invitation_id) if invitation_id is not None else None

    def list_invitations(self, workspace_id: str) -> list[Invitation]:
        return sorted(
            (
                invitation
                for invitation in self._invitations.values()
                if invitation.workspace_id == workspace_id
            ),
            key=lambda invitation: (invitation.created_at, invitation.invitation_id),
        )

    def save_quota(self, quota: WorkspaceQuota) -> None:
        self._quotas[quota.workspace_id] = quota

    def get_quota(self, workspace_id: str) -> WorkspaceQuota | None:
        return self._quotas.get(workspace_id)


class TenancyService:
    """Application service for workspace membership, invitations, and quotas."""

    def __init__(
        self,
        *,
        store: TenancyStore | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store: TenancyStore = store if store is not None else InMemoryTenancyStore()
        self._clock = clock
        self._lock = RLock()

    def _now(self) -> datetime:
        raw = datetime.now(timezone.utc) if self._clock is None else self._clock()
        return ensure_utc(raw, field_name="now")

    @staticmethod
    def _validate_ttl(ttl: object) -> timedelta:
        if (
            not isinstance(ttl, timedelta)
            or ttl <= timedelta(0)
            or ttl > MAX_INVITATION_TTL
        ):
            raise TenancyValidationError(
                "Invitation TTL must be positive and at most 30 days",
                details={"field": "ttl"},
            )
        return ttl

    def _require_permission_locked(
        self,
        principal_id: str,
        workspace_id: str,
        permission: Permission,
    ) -> Membership:
        if self._store.get_workspace(workspace_id) is None:
            raise WorkspaceNotFoundError(workspace_id)
        membership = self._store.get_membership(workspace_id, principal_id)
        if membership is None or not membership.has_permission(permission):
            raise PermissionDeniedError(
                workspace_id=workspace_id,
                principal_id=principal_id,
                required_permission=permission.value,
            )
        return membership

    def _ensure_role_authority(
        self,
        actor: Membership,
        target_role: Role,
    ) -> None:
        if actor.role is Role.OWNER:
            return
        if actor.role is Role.ADMIN and target_role in {Role.EDITOR, Role.VIEWER}:
            return
        raise PermissionDeniedError(
            workspace_id=actor.workspace_id,
            principal_id=actor.principal_id,
            required_permission=Permission.MEMBERS_WRITE.value,
            reason="role_authority",
        )

    def _owner_count_locked(self, workspace_id: str) -> int:
        return sum(
            1
            for membership in self._store.list_memberships(workspace_id=workspace_id)
            if membership.role is Role.OWNER
        )

    def _unique_generated_slug_locked(self, name: str) -> str:
        existing = {workspace.slug for workspace in self._store.list_workspaces()}
        base = slugify_workspace_name(name)
        if base not in existing:
            return base
        for suffix in range(2, _MAX_AUTO_SLUG_ATTEMPTS + 1):
            tail = f"-{suffix}"
            candidate = f"{base[: 64 - len(tail)].rstrip('-')}{tail}"
            if candidate not in existing:
                return validate_slug(candidate)
        return validate_slug(f"ws-{secrets.token_hex(8)}")

    def _unique_invitation_id_locked(self) -> str:
        while True:
            candidate = f"inv_{secrets.token_hex(8)}"
            if self._store.get_invitation(candidate) is None:
                return candidate

    def _new_token_locked(self) -> tuple[str, str]:
        for _ in range(5):
            token = secrets.token_urlsafe(32)
            token_hash = hash_invitation_token(token)
            if self._store.get_invitation_by_token_hash(token_hash) is None:
                return token, token_hash
        raise TenancyError("Unable to generate a unique invitation token")

    def create_workspace(
        self,
        owner_id: str,
        name: str,
        *,
        workspace_id: str | None = None,
        slug: str | None = None,
    ) -> Workspace:
        """Create a workspace and its founding owner membership."""

        normalized_owner = validate_identifier(owner_id, field_name="owner_id")
        normalized_name = validate_display_name(name)
        normalized_id = (
            validate_workspace_id(workspace_id)
            if workspace_id is not None
            else f"ws_{secrets.token_hex(8)}"
        )
        explicit_slug = validate_slug(slug) if slug is not None else None
        now = self._now()
        with self._lock:
            if self._store.get_workspace(normalized_id) is not None:
                raise WorkspaceConflictError(normalized_id)
            if explicit_slug is not None:
                if any(
                    existing.slug == explicit_slug
                    for existing in self._store.list_workspaces()
                ):
                    raise WorkspaceSlugConflictError(explicit_slug)
                resolved_slug = explicit_slug
            else:
                resolved_slug = self._unique_generated_slug_locked(normalized_name)
            workspace = Workspace(
                workspace_id=normalized_id,
                name=normalized_name,
                slug=resolved_slug,
                owner_id=normalized_owner,
                created_at=now,
            )
            membership = Membership(
                workspace_id=normalized_id,
                principal_id=normalized_owner,
                role=Role.OWNER,
                joined_at=now,
            )
            self._store.save_workspace(workspace)
            self._store.save_membership(membership)
            return workspace

    def get_workspace(self, workspace_id: str) -> Workspace:
        """Return a workspace by ID or raise ``WorkspaceNotFoundError``."""

        normalized = validate_workspace_id(workspace_id)
        with self._lock:
            workspace = self._store.get_workspace(normalized)
        if workspace is None:
            raise WorkspaceNotFoundError(normalized)
        return workspace

    def list_workspaces(self, principal_id: str) -> list[Workspace]:
        """List only the workspaces where *principal_id* has a membership."""

        normalized = validate_identifier(principal_id, field_name="principal_id")
        with self._lock:
            memberships = self._store.list_memberships(principal_id=normalized)
            workspaces = [
                workspace
                for membership in memberships
                if (workspace := self._store.get_workspace(membership.workspace_id))
                is not None
            ]
        return sorted(workspaces, key=lambda workspace: workspace.workspace_id)

    def require_permission(
        self,
        principal_id: str,
        workspace_id: str,
        permission: Permission | str,
    ) -> Membership:
        """Return the membership or raise when the permission is missing."""

        normalized_principal = validate_identifier(principal_id, field_name="principal_id")
        normalized_workspace = validate_workspace_id(workspace_id)
        normalized_permission = coerce_permission(permission)
        with self._lock:
            return self._require_permission_locked(
                normalized_principal,
                normalized_workspace,
                normalized_permission,
            )

    def list_members(self, actor_id: str, workspace_id: str) -> list[Membership]:
        """List workspace memberships for a caller with ``members:read``."""

        normalized_actor = validate_identifier(actor_id, field_name="actor_id")
        normalized_workspace = validate_workspace_id(workspace_id)
        with self._lock:
            self._require_permission_locked(
                normalized_actor,
                normalized_workspace,
                Permission.MEMBERS_READ,
            )
            return self._store.list_memberships(workspace_id=normalized_workspace)

    def change_member_role(
        self,
        actor_id: str,
        workspace_id: str,
        principal_id: str,
        role: Role | str,
    ) -> Membership:
        """Change a member role while enforcing role authority and owner safety."""

        normalized_actor = validate_identifier(actor_id, field_name="actor_id")
        normalized_workspace = validate_workspace_id(workspace_id)
        normalized_principal = validate_identifier(principal_id, field_name="principal_id")
        new_role = coerce_role(role)
        with self._lock:
            actor = self._require_permission_locked(
                normalized_actor,
                normalized_workspace,
                Permission.MEMBERS_WRITE,
            )
            target = self._store.get_membership(normalized_workspace, normalized_principal)
            if target is None:
                raise MembershipNotFoundError(normalized_workspace, normalized_principal)
            self._ensure_role_authority(actor, target.role)
            self._ensure_role_authority(actor, new_role)
            if target.role is Role.OWNER and new_role is not Role.OWNER:
                if self._owner_count_locked(normalized_workspace) <= 1:
                    raise LastOwnerError(normalized_workspace)
            if target.role is new_role:
                return target
            updated = replace(target, role=new_role)
            self._store.save_membership(updated)
            return updated

    def remove_member(
        self,
        actor_id: str,
        workspace_id: str,
        principal_id: str,
    ) -> bool:
        """Remove a member, returning ``False`` when already absent."""

        normalized_actor = validate_identifier(actor_id, field_name="actor_id")
        normalized_workspace = validate_workspace_id(workspace_id)
        normalized_principal = validate_identifier(principal_id, field_name="principal_id")
        with self._lock:
            actor = self._require_permission_locked(
                normalized_actor,
                normalized_workspace,
                Permission.MEMBERS_WRITE,
            )
            target = self._store.get_membership(normalized_workspace, normalized_principal)
            if target is None:
                return False
            self._ensure_role_authority(actor, target.role)
            if target.role is Role.OWNER and self._owner_count_locked(normalized_workspace) <= 1:
                raise LastOwnerError(normalized_workspace)
            return self._store.delete_membership(normalized_workspace, normalized_principal)

    def invite_member(
        self,
        actor_id: str,
        workspace_id: str,
        invitee_id: str,
        role: Role | str,
        *,
        ttl: timedelta = DEFAULT_INVITATION_TTL,
    ) -> IssuedInvitation:
        """Create a single-use invitation and return its token exactly once."""

        normalized_actor = validate_identifier(actor_id, field_name="actor_id")
        normalized_workspace = validate_workspace_id(workspace_id)
        normalized_invitee = validate_identifier(invitee_id, field_name="invitee_id")
        target_role = coerce_role(role)
        normalized_ttl = self._validate_ttl(ttl)
        now = self._now()
        with self._lock:
            actor = self._require_permission_locked(
                normalized_actor,
                normalized_workspace,
                Permission.MEMBERS_WRITE,
            )
            self._ensure_role_authority(actor, target_role)
            if self._store.get_membership(normalized_workspace, normalized_invitee) is not None:
                raise AlreadyMemberError(normalized_workspace, normalized_invitee)
            for existing in self._store.list_invitations(normalized_workspace):
                if (
                    existing.invitee_id == normalized_invitee
                    and existing.status(now) is InvitationStatus.PENDING
                ):
                    raise PendingInvitationError(normalized_workspace, normalized_invitee)
            token, token_hash = self._new_token_locked()
            invitation = Invitation(
                invitation_id=self._unique_invitation_id_locked(),
                workspace_id=normalized_workspace,
                invitee_id=normalized_invitee,
                role=target_role,
                token_hash=token_hash,
                invited_by=normalized_actor,
                created_at=now,
                expires_at=now + normalized_ttl,
            )
            self._store.save_invitation(invitation)
            return IssuedInvitation(invitation=invitation, token=token)

    def accept_invitation(self, token: str, principal_id: str) -> Membership:
        """Accept a valid, unexpired, single-use invitation for the invited principal."""

        validated_token = validate_invitation_token(token)
        normalized_principal = validate_identifier(principal_id, field_name="principal_id")
        token_hash = hash_invitation_token(validated_token)
        now = self._now()
        with self._lock:
            invitation = self._store.get_invitation_by_token_hash(token_hash)
            if invitation is None or not hmac.compare_digest(
                invitation.token_hash,
                token_hash,
            ):
                raise InvitationNotFoundError()
            status = invitation.status(now)
            if status is InvitationStatus.ACCEPTED:
                raise InvitationAlreadyAcceptedError(invitation.invitation_id)
            if status is InvitationStatus.REVOKED:
                raise InvitationRevokedError(invitation.invitation_id)
            if status is InvitationStatus.EXPIRED:
                raise InvitationExpiredError(
                    invitation_id=invitation.invitation_id,
                    workspace_id=invitation.workspace_id,
                    expires_at=invitation.expires_at,
                )
            if invitation.invitee_id != normalized_principal:
                raise InvitationPrincipalMismatchError(invitation.invitation_id)
            if self._store.get_workspace(invitation.workspace_id) is None:
                raise WorkspaceNotFoundError(invitation.workspace_id)
            if self._store.get_membership(invitation.workspace_id, normalized_principal) is not None:
                raise AlreadyMemberError(invitation.workspace_id, normalized_principal)
            membership = Membership(
                workspace_id=invitation.workspace_id,
                principal_id=normalized_principal,
                role=invitation.role,
                joined_at=now,
            )
            accepted = replace(
                invitation,
                accepted_at=now,
                accepted_by=normalized_principal,
            )
            try:
                self._store.save_membership(membership)
                self._store.save_invitation(accepted)
            except Exception:
                self._store.delete_membership(invitation.workspace_id, normalized_principal)
                raise
            return membership

    def revoke_invitation(self, actor_id: str, invitation_id: str) -> Invitation:
        """Revoke a pending invitation; repeated revocation is idempotent."""

        normalized_actor = validate_identifier(actor_id, field_name="actor_id")
        normalized_id = validate_identifier(invitation_id, field_name="invitation_id")
        now = self._now()
        with self._lock:
            invitation = self._store.get_invitation(normalized_id)
            if invitation is None:
                raise InvitationNotFoundError(invitation_id=normalized_id)
            actor = self._require_permission_locked(
                normalized_actor,
                invitation.workspace_id,
                Permission.MEMBERS_WRITE,
            )
            self._ensure_role_authority(actor, invitation.role)
            status = invitation.status(now)
            if status is InvitationStatus.ACCEPTED:
                raise InvitationAlreadyAcceptedError(invitation.invitation_id)
            if status is InvitationStatus.REVOKED:
                return invitation
            revoked = replace(invitation, revoked_at=now)
            self._store.save_invitation(revoked)
            return revoked

    def list_invitations(self, actor_id: str, workspace_id: str) -> list[Invitation]:
        """List invitation metadata for a workspace without exposing plaintext tokens."""

        normalized_actor = validate_identifier(actor_id, field_name="actor_id")
        normalized_workspace = validate_workspace_id(workspace_id)
        with self._lock:
            self._require_permission_locked(
                normalized_actor,
                normalized_workspace,
                Permission.MEMBERS_READ,
            )
            return self._store.list_invitations(normalized_workspace)

    def get_workspace_quota(self, workspace_id: str) -> WorkspaceQuota:
        """Return the configured quota or the safe default for a workspace."""

        normalized = validate_workspace_id(workspace_id)
        with self._lock:
            if self._store.get_workspace(normalized) is None:
                raise WorkspaceNotFoundError(normalized)
            return self._store.get_quota(normalized) or WorkspaceQuota(normalized)

    def set_workspace_quota(
        self,
        actor_id: str,
        workspace_id: str,
        *,
        max_workflows: int,
        max_concurrent_runs: int,
    ) -> WorkspaceQuota:
        """Replace a workspace quota for callers with ``workspace:write``."""

        normalized_actor = validate_identifier(actor_id, field_name="actor_id")
        normalized_workspace = validate_workspace_id(workspace_id)
        quota = WorkspaceQuota(
            workspace_id=normalized_workspace,
            max_workflows=max_workflows,
            max_concurrent_runs=max_concurrent_runs,
        )
        with self._lock:
            self._require_permission_locked(
                normalized_actor,
                normalized_workspace,
                Permission.WORKSPACE_WRITE,
            )
            self._store.save_quota(quota)
            return quota

    def workflow_repository(
        self,
        guard: RepositoryIsolationGuard,
        principal_id: str,
        workspace_id: str,
    ) -> GuardedWorkflowRepository:
        """Bind a guarded workflow repository to an authorized principal."""

        normalized_principal = validate_identifier(principal_id, field_name="principal_id")
        normalized_workspace = validate_workspace_id(workspace_id)
        self.require_permission(
            normalized_principal,
            normalized_workspace,
            Permission.WORKSPACE_READ,
        )
        return guard.workflow_repository(
            normalized_workspace,
            actor_id=normalized_principal,
            authorize=lambda permission: self.require_permission(
                normalized_principal,
                normalized_workspace,
                permission,
            ),
        )

    def run_repository(
        self,
        guard: RepositoryIsolationGuard,
        principal_id: str,
        workspace_id: str,
    ) -> GuardedRunRepository:
        """Bind a guarded run repository to an authorized principal."""

        normalized_principal = validate_identifier(principal_id, field_name="principal_id")
        normalized_workspace = validate_workspace_id(workspace_id)
        self.require_permission(
            normalized_principal,
            normalized_workspace,
            Permission.WORKSPACE_READ,
        )
        return guard.run_repository(
            normalized_workspace,
            actor_id=normalized_principal,
            authorize=lambda permission: self.require_permission(
                normalized_principal,
                normalized_workspace,
                permission,
            ),
        )


__all__ = [
    "DEFAULT_INVITATION_TTL",
    "MAX_INVITATION_TTL",
    "InMemoryTenancyStore",
    "TenancyService",
    "TenancyStore",
]
