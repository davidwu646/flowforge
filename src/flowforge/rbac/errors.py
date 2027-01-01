"""Structured errors raised by FlowForge role-based access control."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from ..domain.errors import FlowForgeError


def _safe_value(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


class RbacError(FlowForgeError):
    """Base class for RBAC validation, policy, and state failures."""

    code = "RBAC_ERROR"


class RbacValidationError(RbacError, ValueError):
    """Raised when RBAC input or model state is invalid."""

    code = "RBAC_VALIDATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.field = field
        self.reason = reason
        merged = dict(details) if details is not None else {}
        if field is not None:
            merged.setdefault("field", field)
        if reason is not None:
            merged.setdefault("reason", reason)
        super().__init__(message, details=merged)


class InvalidPermissionError(RbacValidationError):
    """Raised when a permission string is malformed."""

    code = "INVALID_PERMISSION"

    def __init__(
        self,
        permission: object,
        *,
        reason: str,
        message: str | None = None,
    ) -> None:
        self.permission = permission
        text = message or f"Invalid permission {permission!r}: {reason}"
        super().__init__(
            text,
            field="permission",
            reason=reason,
            details={
                "permission": _safe_value(permission),
                "value_type": type(permission).__name__,
            },
        )


class UnknownRoleError(RbacError):
    """Raised when an operation references a role that is not registered."""

    code = "UNKNOWN_ROLE"

    def __init__(
        self,
        role_id: str,
        *,
        parent_of: str | None = None,
        operation: str = "resolve",
    ) -> None:
        self.role_id = role_id
        self.parent_of = parent_of
        self.operation = operation
        details: dict[str, Any] = {
            "role_id": role_id,
            "operation": operation,
        }
        if parent_of is not None:
            details["parent_of"] = parent_of
        super().__init__(f"Role {role_id!r} is unknown", details=details)


RoleNotFoundError = UnknownRoleError


class DuplicateRoleError(RbacError):
    """Raised when a role identifier is registered more than once."""

    code = "DUPLICATE_ROLE"

    def __init__(self, role_id: str) -> None:
        self.role_id = role_id
        super().__init__(
            f"Role {role_id!r} already exists",
            details={"role_id": role_id},
        )


class RoleCycleError(RbacError):
    """Raised when role inheritance contains a directed cycle."""

    code = "ROLE_CYCLE"

    def __init__(self, role_id: str, *, cycle: Sequence[str]) -> None:
        self.role_id = role_id
        self.cycle = tuple(cycle)
        rendered = " -> ".join(self.cycle)
        super().__init__(
            f"Role inheritance cycle detected: {rendered}",
            details={"role_id": role_id, "cycle": list(self.cycle)},
        )


class RoleDepthExceededError(RbacError):
    """Raised when role inheritance exceeds the configured depth limit."""

    code = "ROLE_INHERITANCE_DEPTH_EXCEEDED"

    def __init__(
        self,
        role_id: str,
        *,
        max_depth: int,
        chain: Sequence[str],
    ) -> None:
        self.role_id = role_id
        self.max_depth = max_depth
        self.chain = tuple(chain)
        super().__init__(
            f"Role inheritance for {role_id!r} exceeds max depth {max_depth}",
            details={
                "role_id": role_id,
                "max_depth": max_depth,
                "chain": list(self.chain),
            },
        )


class DuplicateAssignmentError(RbacError):
    """Raised when the same role assignment already exists in scope."""

    code = "DUPLICATE_ASSIGNMENT"

    def __init__(
        self,
        *,
        subject_id: str,
        role_id: str,
        tenant_id: str,
        workspace_id: str | None = None,
    ) -> None:
        self.subject_id = subject_id
        self.role_id = role_id
        self.tenant_id = tenant_id
        self.workspace_id = workspace_id
        super().__init__(
            f"Role {role_id!r} is already assigned to {subject_id!r}",
            details={
                "subject_id": subject_id,
                "role_id": role_id,
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
            },
        )


DuplicateRoleAssignmentError = DuplicateAssignmentError


class AssignmentNotFoundError(RbacError):
    """Raised when a role assignment cannot be found in the requested scope."""

    code = "ASSIGNMENT_NOT_FOUND"

    def __init__(
        self,
        *,
        subject_id: str,
        role_id: str,
        tenant_id: str,
        workspace_id: str | None = None,
    ) -> None:
        self.subject_id = subject_id
        self.role_id = role_id
        self.tenant_id = tenant_id
        self.workspace_id = workspace_id
        super().__init__(
            f"Role assignment for {subject_id!r} and {role_id!r} was not found",
            details={
                "subject_id": subject_id,
                "role_id": role_id,
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
            },
        )


class AssignmentExpiredError(RbacError):
    """Raised when an assignment is expired at the evaluated instant."""

    code = "ASSIGNMENT_EXPIRED"

    def __init__(
        self,
        *,
        subject_id: str,
        role_id: str,
        tenant_id: str,
        expires_at: datetime,
        workspace_id: str | None = None,
    ) -> None:
        self.subject_id = subject_id
        self.role_id = role_id
        self.tenant_id = tenant_id
        self.workspace_id = workspace_id
        self.expires_at = expires_at
        super().__init__(
            f"Role assignment for {subject_id!r} expired at {expires_at.isoformat()}",
            details={
                "subject_id": subject_id,
                "role_id": role_id,
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "expires_at": expires_at.isoformat(),
            },
        )


class PolicyConflictError(RbacError):
    """Raised when role definitions conflict with an existing policy."""

    code = "POLICY_CONFLICT"

    def __init__(
        self,
        *,
        reason: str,
        conflicting_roles: Sequence[str] = (),
        permission: str | None = None,
    ) -> None:
        self.reason = reason
        self.conflicting_roles = tuple(conflicting_roles)
        self.permission = permission
        details: dict[str, Any] = {
            "reason": reason,
            "conflicting_roles": list(self.conflicting_roles),
        }
        if permission is not None:
            details["permission"] = permission
        super().__init__(
            "RBAC policy conflict: " + ", ".join(self.conflicting_roles or (reason,)),
            details=details,
        )


class RoleInUseError(RbacError):
    """Raised when deleting a role would orphan assignments or child roles."""

    code = "ROLE_IN_USE"

    def __init__(
        self,
        role_id: str,
        *,
        assignment_count: int = 0,
        child_roles: Sequence[str] = (),
    ) -> None:
        self.role_id = role_id
        self.assignment_count = assignment_count
        self.child_roles = tuple(child_roles)
        super().__init__(
            f"Role {role_id!r} is still in use",
            details={
                "role_id": role_id,
                "assignment_count": assignment_count,
                "child_roles": list(self.child_roles),
            },
        )


class SystemRoleError(RbacError):
    """Raised when an operation attempts to delete a system role."""

    code = "SYSTEM_ROLE_PROTECTED"

    def __init__(self, role_id: str, *, operation: str = "delete") -> None:
        self.role_id = role_id
        self.operation = operation
        super().__init__(
            f"System role {role_id!r} cannot be {operation}d",
            details={"role_id": role_id, "operation": operation},
        )


class StateImportError(RbacError):
    """Raised when exported RBAC state is malformed or inconsistent."""

    code = "RBAC_STATE_IMPORT_INVALID"

    def __init__(
        self,
        message: str,
        *,
        reason: str = "invalid_state",
        field: str | None = None,
        details: Mapping[str, Any] | None = None,
        cause: Exception | None = None,
    ) -> None:
        self.reason = reason
        self.field = field
        self.cause = cause
        merged = dict(details) if details is not None else {}
        merged.setdefault("reason", reason)
        if field is not None:
            merged.setdefault("field", field)
        if cause is not None and hasattr(cause, "code"):
            merged.setdefault("cause_code", cause.code)
        super().__init__(message, details=merged)


__all__ = [
    "AssignmentExpiredError",
    "AssignmentNotFoundError",
    "DuplicateAssignmentError",
    "DuplicateRoleAssignmentError",
    "DuplicateRoleError",
    "InvalidPermissionError",
    "PolicyConflictError",
    "RbacError",
    "RbacValidationError",
    "RoleCycleError",
    "RoleDepthExceededError",
    "RoleInUseError",
    "RoleNotFoundError",
    "StateImportError",
    "SystemRoleError",
    "UnknownRoleError",
]
