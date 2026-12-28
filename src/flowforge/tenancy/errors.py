"""Structured errors raised by FlowForge multi-tenant workspaces."""

from __future__ import annotations

from datetime import datetime

from ..domain.errors import FlowForgeError


class TenancyError(FlowForgeError):
    """Base class for workspace, membership, invitation, and isolation failures."""

    code = "TENANCY_ERROR"


class TenancyValidationError(TenancyError):
    """Raised when tenancy input or model state is invalid."""

    code = "TENANCY_VALIDATION_ERROR"


class WorkspaceNotFoundError(TenancyError):
    """Raised when a workspace identifier is unknown."""

    code = "WORKSPACE_NOT_FOUND"

    def __init__(self, workspace_id: str) -> None:
        self.workspace_id = workspace_id
        super().__init__(
            f"Workspace {workspace_id!r} was not found",
            details={"workspace_id": workspace_id},
        )


class WorkspaceConflictError(TenancyError):
    """Raised when a workspace ID is already in use."""

    code = "WORKSPACE_CONFLICT"

    def __init__(self, workspace_id: str) -> None:
        self.workspace_id = workspace_id
        super().__init__(
            f"Workspace {workspace_id!r} already exists",
            details={"workspace_id": workspace_id},
        )


class WorkspaceSlugConflictError(TenancyError):
    """Raised when a workspace slug is already in use."""

    code = "WORKSPACE_SLUG_CONFLICT"

    def __init__(self, slug: str) -> None:
        self.slug = slug
        super().__init__(
            f"Workspace slug {slug!r} already exists",
            details={"slug": slug},
        )


class MembershipNotFoundError(TenancyError):
    """Raised when a principal is not a member of a workspace."""

    code = "MEMBERSHIP_NOT_FOUND"

    def __init__(self, workspace_id: str, principal_id: str) -> None:
        self.workspace_id = workspace_id
        self.principal_id = principal_id
        super().__init__(
            "Workspace membership was not found",
            details={
                "workspace_id": workspace_id,
                "principal_id": principal_id,
            },
        )


class AlreadyMemberError(TenancyError):
    """Raised when an invitation or membership would duplicate a member."""

    code = "ALREADY_MEMBER"

    def __init__(self, workspace_id: str, principal_id: str) -> None:
        self.workspace_id = workspace_id
        self.principal_id = principal_id
        super().__init__(
            "Principal is already a member of the workspace",
            details={
                "workspace_id": workspace_id,
                "principal_id": principal_id,
            },
        )


class PermissionDeniedError(TenancyError):
    """Raised when a principal lacks a workspace permission or role authority."""

    code = "WORKSPACE_PERMISSION_DENIED"

    def __init__(
        self,
        *,
        workspace_id: str,
        required_permission: str,
        principal_id: str | None = None,
        reason: str = "insufficient_permission",
    ) -> None:
        self.workspace_id = workspace_id
        self.required_permission = required_permission
        self.principal_id = principal_id
        self.reason = reason
        details = {
            "workspace_id": workspace_id,
            "required_permission": required_permission,
            "reason": reason,
        }
        if principal_id is not None:
            details["principal_id"] = principal_id
        super().__init__(
            "Principal is not authorized for this workspace operation",
            details=details,
        )


class LastOwnerError(TenancyError):
    """Raised when an operation would leave a workspace without an owner."""

    code = "LAST_WORKSPACE_OWNER"

    def __init__(self, workspace_id: str) -> None:
        self.workspace_id = workspace_id
        super().__init__(
            "A workspace must retain at least one owner",
            details={"workspace_id": workspace_id},
        )


class InvitationError(TenancyError):
    """Base class for invitation lifecycle failures."""

    code = "INVITATION_ERROR"


class InvitationNotFoundError(InvitationError):
    """Raised when an invitation token or identifier is unknown.

    The supplied token is never included in the message or details.
    """

    code = "INVITATION_NOT_FOUND"

    def __init__(self, *, invitation_id: str | None = None) -> None:
        self.invitation_id = invitation_id
        if invitation_id is None:
            super().__init__("Invitation token is invalid or unknown")
        else:
            super().__init__(
                f"Invitation {invitation_id!r} was not found",
                details={"invitation_id": invitation_id},
            )


class InvitationExpiredError(InvitationError):
    """Raised when an invitation is accepted at or after its expiry time."""

    code = "INVITATION_EXPIRED"

    def __init__(
        self,
        *,
        invitation_id: str,
        workspace_id: str,
        expires_at: datetime,
    ) -> None:
        self.invitation_id = invitation_id
        self.workspace_id = workspace_id
        self.expires_at = expires_at
        super().__init__(
            "Invitation has expired",
            details={
                "invitation_id": invitation_id,
                "workspace_id": workspace_id,
                "expires_at": expires_at.isoformat(),
            },
        )


class InvitationAlreadyAcceptedError(InvitationError):
    """Raised when a single-use invitation has already been accepted."""

    code = "INVITATION_ALREADY_ACCEPTED"

    def __init__(self, invitation_id: str) -> None:
        self.invitation_id = invitation_id
        super().__init__(
            "Invitation has already been accepted",
            details={"invitation_id": invitation_id},
        )


class InvitationRevokedError(InvitationError):
    """Raised when a revoked invitation is presented for acceptance."""

    code = "INVITATION_REVOKED"

    def __init__(self, invitation_id: str) -> None:
        self.invitation_id = invitation_id
        super().__init__(
            "Invitation has been revoked",
            details={"invitation_id": invitation_id},
        )


class InvitationPrincipalMismatchError(InvitationError):
    """Raised when an invitation is accepted by a different principal."""

    code = "INVITATION_PRINCIPAL_MISMATCH"

    def __init__(self, invitation_id: str) -> None:
        self.invitation_id = invitation_id
        super().__init__(
            "Invitation is not valid for this principal",
            details={"invitation_id": invitation_id},
        )


class PendingInvitationError(InvitationError):
    """Raised when an unexpired invitation already targets a principal."""

    code = "PENDING_INVITATION"

    def __init__(self, workspace_id: str, invitee_id: str) -> None:
        self.workspace_id = workspace_id
        self.invitee_id = invitee_id
        super().__init__(
            "A pending invitation already exists for this principal",
            details={
                "workspace_id": workspace_id,
                "invitee_id": invitee_id,
            },
        )


class CrossTenantAccessError(TenancyError):
    """Raised when a workspace attempts to access another tenant's resource."""

    code = "CROSS_TENANT_ACCESS_DENIED"

    def __init__(
        self,
        *,
        workspace_id: str,
        resource_type: str,
        resource_id: str,
        operation: str,
    ) -> None:
        self.workspace_id = workspace_id
        self.resource_type = resource_type
        self.resource_id = resource_id
        self.operation = operation
        super().__init__(
            "Access to the requested resource is denied for this workspace",
            details={
                "workspace_id": workspace_id,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "operation": operation,
                "reason": "cross_tenant_access",
            },
        )


class WorkspaceQuotaExceededError(TenancyError):
    """Raised when a workspace exceeds its workflow or concurrent-run limit."""

    code = "WORKSPACE_QUOTA_EXCEEDED"

    def __init__(
        self,
        *,
        workspace_id: str,
        resource: str,
        limit: int,
        current: int,
    ) -> None:
        self.workspace_id = workspace_id
        self.resource = resource
        self.limit = limit
        self.current = current
        super().__init__(
            f"Workspace quota exceeded for {resource}",
            details={
                "workspace_id": workspace_id,
                "resource": resource,
                "limit": limit,
                "current": current,
            },
        )


class TenancyAuditError(TenancyError):
    """Raised when the injected tenancy audit hook fails."""

    code = "TENANCY_AUDIT_ERROR"

    def __init__(self) -> None:
        super().__init__("Unable to record tenancy audit event")


__all__ = [
    "AlreadyMemberError",
    "CrossTenantAccessError",
    "InvitationAlreadyAcceptedError",
    "InvitationError",
    "InvitationExpiredError",
    "InvitationNotFoundError",
    "InvitationPrincipalMismatchError",
    "InvitationRevokedError",
    "LastOwnerError",
    "MembershipNotFoundError",
    "PendingInvitationError",
    "PermissionDeniedError",
    "TenancyAuditError",
    "TenancyError",
    "TenancyValidationError",
    "WorkspaceConflictError",
    "WorkspaceNotFoundError",
    "WorkspaceQuotaExceededError",
    "WorkspaceSlugConflictError",
]
