"""Thread-safe in-memory storage for RBAC roles and assignments."""

from __future__ import annotations

from collections.abc import Iterable
from threading import RLock

from .errors import DuplicateAssignmentError, DuplicateRoleError
from .models import Role, RoleAssignment


def assignment_key(
    *,
    subject_id: str,
    role_id: str,
    tenant_id: str,
    workspace_id: str | None = None,
) -> tuple[str, str, str, str]:
    """Return the canonical key for one in-scope role assignment."""

    return (subject_id, tenant_id, workspace_id or "", role_id)


class InMemoryRbacStore:
    """Thread-safe in-memory storage for roles and role assignments."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._roles: dict[str, Role] = {}
        self._assignments: dict[tuple[str, str, str, str], RoleAssignment] = {}

    def save_role(self, role: Role, *, overwrite: bool = False) -> None:
        with self._lock:
            if not overwrite and role.id in self._roles:
                raise DuplicateRoleError(role.id)
            self._roles[role.id] = role

    def get_role(self, role_id: str) -> Role | None:
        with self._lock:
            return self._roles.get(role_id)

    def list_roles(self) -> tuple[Role, ...]:
        with self._lock:
            return tuple(self._roles[key] for key in sorted(self._roles))

    def replace_roles(self, roles: Iterable[Role]) -> None:
        replacement = {role.id: role for role in roles}
        with self._lock:
            self._roles = replacement

    def delete_role(self, role_id: str) -> bool:
        with self._lock:
            return self._roles.pop(role_id, None) is not None

    def save_assignment(
        self,
        assignment: RoleAssignment,
        *,
        overwrite: bool = False,
    ) -> None:
        key = self._assignment_key(assignment)
        with self._lock:
            if not overwrite and key in self._assignments:
                raise DuplicateAssignmentError(
                    subject_id=assignment.subject_id,
                    role_id=assignment.role_id,
                    tenant_id=assignment.tenant_id,
                    workspace_id=assignment.workspace_id,
                )
            self._assignments[key] = assignment

    def get_assignment(
        self,
        *,
        subject_id: str,
        role_id: str,
        tenant_id: str,
        workspace_id: str | None = None,
    ) -> RoleAssignment | None:
        key = assignment_key(
            subject_id=subject_id,
            role_id=role_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
        with self._lock:
            return self._assignments.get(key)

    def delete_assignment(
        self,
        *,
        subject_id: str,
        role_id: str,
        tenant_id: str,
        workspace_id: str | None = None,
    ) -> RoleAssignment | None:
        key = assignment_key(
            subject_id=subject_id,
            role_id=role_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
        with self._lock:
            return self._assignments.pop(key, None)

    def list_assignments(self) -> tuple[RoleAssignment, ...]:
        with self._lock:
            return tuple(
                sorted(
                    self._assignments.values(),
                    key=lambda item: (
                        item.subject_id,
                        item.tenant_id,
                        item.workspace_id or "",
                        item.role_id,
                    ),
                )
            )

    def replace_assignments(self, assignments: Iterable[RoleAssignment]) -> None:
        replacement = {self._assignment_key(item): item for item in assignments}
        with self._lock:
            self._assignments = replacement

    @staticmethod
    def _assignment_key(
        assignment: RoleAssignment,
    ) -> tuple[str, str, str, str]:
        return assignment_key(
            subject_id=assignment.subject_id,
            role_id=assignment.role_id,
            tenant_id=assignment.tenant_id,
            workspace_id=assignment.workspace_id,
        )


__all__ = ["InMemoryRbacStore", "assignment_key"]
