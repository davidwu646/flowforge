"""In-memory RBAC service with role lifecycle and portable state."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from threading import RLock
from typing import Any

from .errors import (
    AssignmentNotFoundError,
    DuplicateRoleError,
    RbacValidationError,
    RoleInUseError,
    StateImportError,
    SystemRoleError,
    UnknownRoleError,
)
from .models import (
    AccessDecision,
    AccessRequest,
    Permission,
    Role,
    RoleAssignment,
)
from .policy import MAX_ROLE_DEPTH, InMemoryRbacStore, PolicyEngine
from .role_defaults import default_role_definitions
from .state import (
    STATE_SCHEMA_VERSION,
    decode_state,
    parse_state_assignments,
    parse_state_roles,
)


def _coerce_collection(
    values: Iterable[Any],
    *,
    field_name: str,
) -> frozenset[Any]:
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Iterable):
        raise RbacValidationError(
            f"{field_name} must be an iterable, not {type(values).__name__}",
            field=field_name,
            reason="invalid_type",
        )
    return frozenset(values)


class RbacService:
    """High-level in-memory RBAC facade used by applications and tests."""

    def __init__(
        self,
        *,
        store: InMemoryRbacStore | None = None,
        clock: Callable[[], datetime] | None = None,
        max_depth: int = MAX_ROLE_DEPTH,
        policy: PolicyEngine | None = None,
    ) -> None:
        if policy is not None and not isinstance(policy, PolicyEngine):
            raise RbacValidationError(
                "policy must be a PolicyEngine",
                field="policy",
                reason="invalid_type",
            )
        self.policy = policy if policy is not None else PolicyEngine(
            store=store,
            clock=clock,
            max_depth=max_depth,
        )
        self._lock = RLock()

    @property
    def engine(self) -> PolicyEngine:
        """Alias for :attr:`policy`."""

        return self.policy

    @property
    def store(self) -> InMemoryRbacStore:
        """Return the service's in-memory store."""

        return self.policy.store

    def now(self) -> datetime:
        """Return the service clock normalized to UTC."""

        return self.policy.now()

    def create_role(
        self,
        role_or_id: Role | str,
        name: str | None = None,
        permissions: Iterable[Permission | str] = (),
        *,
        parent_role_ids: Iterable[str] = (),
        description: str = "",
        system: bool = False,
        denied_permissions: Iterable[Permission | str] = (),
    ) -> Role:
        """Create and register a role from a model or definition fields."""

        with self._lock:
            if isinstance(role_or_id, Role):
                role = role_or_id
            else:
                if name is None:
                    raise RbacValidationError(
                        "role name is required",
                        field="name",
                        reason="missing_name",
                    )
                role = Role(
                    id=role_or_id,
                    name=name,
                    permissions=_coerce_collection(permissions, field_name="permissions"),
                    parent_role_ids=_coerce_collection(
                        parent_role_ids,
                        field_name="parent_role_ids",
                    ),
                    description=description,
                    system=system,
                    denied_permissions=_coerce_collection(
                        denied_permissions,
                        field_name="denied_permissions",
                    ),
                )
            return self.policy.register_role(role)

    def get_role(self, role_id: str) -> Role:
        """Return a role or raise :class:`UnknownRoleError`."""

        return self.policy.require_role(role_id)

    def find_role(self, role_id: str) -> Role | None:
        """Return a role, or ``None`` if it is not registered."""

        return self.policy.get_role(role_id)

    def list_roles(self) -> tuple[Role, ...]:
        """Return all roles ordered by id."""

        return self.policy.list_roles()

    def update_role(
        self,
        role_or_id: Role | str,
        *,
        name: str | None = None,
        permissions: Iterable[Permission | str] | None = None,
        parent_role_ids: Iterable[str] | None = None,
        description: str | None = None,
        denied_permissions: Iterable[Permission | str] | None = None,
        system: bool | None = None,
    ) -> Role:
        """Replace selected fields on an existing role atomically."""

        with self._lock:
            if isinstance(role_or_id, Role):
                existing = self.policy.require_role(role_or_id.id)
                replacement = Role(
                    id=existing.id,
                    name=role_or_id.name,
                    permissions=role_or_id.permissions,
                    parent_role_ids=role_or_id.parent_role_ids,
                    description=role_or_id.description,
                    system=role_or_id.system,
                    denied_permissions=role_or_id.denied_permissions,
                )
            else:
                existing = self.policy.require_role(role_or_id)
                replacement = Role(
                    id=existing.id,
                    name=existing.name if name is None else name,
                    permissions=(
                        existing.permissions
                        if permissions is None
                        else _coerce_collection(permissions, field_name="permissions")
                    ),
                    parent_role_ids=(
                        existing.parent_role_ids
                        if parent_role_ids is None
                        else _coerce_collection(
                            parent_role_ids,
                            field_name="parent_role_ids",
                        )
                    ),
                    description=existing.description if description is None else description,
                    system=existing.system if system is None else system,
                    denied_permissions=(
                        existing.denied_permissions
                        if denied_permissions is None
                        else _coerce_collection(
                            denied_permissions,
                            field_name="denied_permissions",
                        )
                    ),
                )
            combined = {
                role.id: role
                for role in self.policy.list_roles()
                if role.id != replacement.id
            }
            combined[replacement.id] = replacement
            self.policy._validate_graph(combined)
            self.store.save_role(replacement, overwrite=True)
            return replacement

    def delete_role(self, role_id: str, *, force: bool = False) -> Role:
        """Delete a non-system role, optionally removing in-use links."""

        with self._lock:
            role = self.policy.require_role(role_id)
            if role.system:
                raise SystemRoleError(role_id, operation="delete")
            assignments = [
                item for item in self.store.list_assignments() if item.role_id == role_id
            ]
            children = [
                item for item in self.policy.list_roles() if role_id in item.parent_role_ids
            ]
            if not force and (assignments or children):
                raise RoleInUseError(
                    role_id,
                    assignment_count=len(assignments),
                    child_roles=sorted(child.id for child in children),
                )
            if children:
                updated_roles = []
                for child in self.policy.list_roles():
                    if child.id == role_id:
                        continue
                    if role_id in child.parent_role_ids:
                        child = Role(
                            id=child.id,
                            name=child.name,
                            permissions=child.permissions,
                            parent_role_ids=child.parent_role_ids - {role_id},
                            description=child.description,
                            system=child.system,
                            denied_permissions=child.denied_permissions,
                        )
                    updated_roles.append(child)
                self.policy.replace_roles(updated_roles)
            self.store.delete_role(role_id)
            if assignments:
                kept = [
                    item for item in self.store.list_assignments() if item.role_id != role_id
                ]
                self.store.replace_assignments(kept)
            return role

    def assign_role(
        self,
        subject_id: RoleAssignment | str,
        role_id: str | None = None,
        tenant_id: str | None = None,
        *,
        workspace_id: str | None = None,
        granted_by: str = "system",
        granted_at: datetime | None = None,
        expires_at: datetime | None = None,
    ) -> RoleAssignment:
        """Assign a role to a subject within a tenant/workspace scope."""

        with self._lock:
            if isinstance(subject_id, RoleAssignment):
                if any(
                    value is not None
                    for value in (role_id, tenant_id, workspace_id, granted_at, expires_at)
                ) or granted_by != "system":
                    raise RbacValidationError(
                        "do not mix a RoleAssignment with assignment fields",
                        field="assignment",
                        reason="conflicting_arguments",
                    )
                assignment = subject_id
            else:
                if role_id is None:
                    raise RbacValidationError(
                        "role_id is required",
                        field="role_id",
                        reason="missing_role_id",
                    )
                if tenant_id is None:
                    raise RbacValidationError(
                        "tenant_id is required",
                        field="tenant_id",
                        reason="missing_tenant_id",
                    )
                assignment = RoleAssignment(
                    subject_id=subject_id,
                    role_id=role_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    granted_by=granted_by,
                    granted_at=granted_at if granted_at is not None else self.now(),
                    expires_at=expires_at,
                )
            if self.policy.get_role(assignment.role_id) is None:
                raise UnknownRoleError(assignment.role_id, operation="assign")
            self.store.save_assignment(assignment)
            return assignment

    def revoke_role(
        self,
        subject_id: RoleAssignment | str,
        role_id: str | None = None,
        tenant_id: str | None = None,
        *,
        workspace_id: str | None = None,
    ) -> RoleAssignment:
        """Revoke and return one role assignment."""

        with self._lock:
            if isinstance(subject_id, RoleAssignment):
                assignment = subject_id
                subject = assignment.subject_id
                role = assignment.role_id
                tenant = assignment.tenant_id
                workspace = assignment.workspace_id
            else:
                if role_id is None or tenant_id is None:
                    raise RbacValidationError(
                        "role_id and tenant_id are required",
                        field="role_id",
                        reason="missing_argument",
                    )
                subject, role, tenant, workspace = (
                    subject_id,
                    role_id,
                    tenant_id,
                    workspace_id,
                )
            removed = self.store.delete_assignment(
                subject_id=subject,
                role_id=role,
                tenant_id=tenant,
                workspace_id=workspace,
            )
            if removed is None:
                raise AssignmentNotFoundError(
                    subject_id=subject,
                    role_id=role,
                    tenant_id=tenant,
                    workspace_id=workspace,
                )
            return removed

    def revoke_assignment(
        self,
        subject_id: RoleAssignment | str,
        role_id: str | None = None,
        tenant_id: str | None = None,
        *,
        workspace_id: str | None = None,
    ) -> RoleAssignment:
        """Alias for :meth:`revoke_role`."""

        return self.revoke_role(
            subject_id,
            role_id,
            tenant_id,
            workspace_id=workspace_id,
        )

    def revoke(
        self,
        subject_id: RoleAssignment | str,
        role_id: str | None = None,
        tenant_id: str | None = None,
        *,
        workspace_id: str | None = None,
    ) -> RoleAssignment:
        """Short alias for :meth:`revoke_role`."""

        return self.revoke_role(
            subject_id,
            role_id,
            tenant_id,
            workspace_id=workspace_id,
        )

    def list_assignments(
        self,
        subject_id: str | None = None,
        tenant_id: str | None = None,
        *,
        workspace_id: str | None = None,
        include_expired: bool = True,
        now: datetime | None = None,
    ) -> list[RoleAssignment]:
        """List assignments filtered by subject, tenant, and workspace."""

        return list(
            self.policy.list_assignments(
                subject_id=subject_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                include_expired=include_expired,
                now=now,
            )
        )

    def check(
        self,
        request: AccessRequest | str | None = None,
        permission: Permission | str | None = None,
        tenant_id: str | None = None,
        *,
        subject_id: str | None = None,
        resource_owner_id: str | None = None,
        context: Mapping[str, Any] | None = None,
        workspace_id: str | None = None,
        now: datetime | None = None,
    ) -> AccessDecision:
        """Evaluate an :class:`AccessRequest` or equivalent fields."""

        if isinstance(request, AccessRequest):
            if any(
                value is not None
                for value in (
                    permission,
                    tenant_id,
                    subject_id,
                    resource_owner_id,
                    context,
                    workspace_id,
                )
            ):
                raise RbacValidationError(
                    "do not mix an AccessRequest with request fields",
                    field="request",
                    reason="conflicting_arguments",
                )
            access_request = request
        else:
            if request is not None:
                if subject_id is not None:
                    raise RbacValidationError(
                        "subject_id was supplied twice",
                        field="subject_id",
                        reason="conflicting_arguments",
                    )
                subject_id = request
            if subject_id is None or permission is None or tenant_id is None:
                raise RbacValidationError(
                    "subject_id, permission, and tenant_id are required",
                    field="request",
                    reason="missing_argument",
                )
            access_request = AccessRequest(
                subject_id=subject_id,
                permission=permission,
                tenant_id=tenant_id,
                resource_owner_id=resource_owner_id,
                context=context if context is not None else {},
                workspace_id=workspace_id,
            )
        return self.policy.explain(access_request, now=now)

    def effective_permissions(
        self,
        subject_id: str,
        tenant_id: str,
        now: datetime | None = None,
        *,
        workspace_id: str | None = None,
    ) -> frozenset[Permission]:
        """Return the subject's resolved active permissions in scope."""

        return self.policy.effective_permissions(
            subject_id,
            tenant_id,
            now,
            workspace_id=workspace_id,
        )

    def seed_default_roles(self) -> tuple[Role, ...]:
        """Install the default viewer/editor/admin/owner roles idempotently."""

        with self._lock:
            definitions = default_role_definitions()
            existing = {role.id: role for role in self.policy.list_roles()}
            pending: list[Role] = []
            for role in definitions:
                current = existing.get(role.id)
                if current is None:
                    pending.append(role)
                elif not current.system:
                    raise DuplicateRoleError(role.id)
            if pending:
                combined = dict(existing)
                combined.update({role.id: role for role in pending})
                self.policy._validate_graph(combined)
                for role in pending:
                    self.store.save_role(role)
            return tuple(self.policy.require_role(role.id) for role in definitions)

    def export_state(self) -> dict[str, Any]:
        """Export all roles and assignments as JSON-serializable data."""

        with self._lock:
            return {
                "schema_version": STATE_SCHEMA_VERSION,
                "roles": [role.to_dict() for role in self.policy.list_roles()],
                "assignments": [
                    assignment.to_dict()
                    for assignment in self.store.list_assignments()
                ],
            }

    def import_state(
        self,
        state: Mapping[str, Any] | str | bytes | bytearray,
        *,
        replace: bool = True,
    ) -> None:
        """Validate and atomically import state produced by :meth:`export_state`."""

        parsed = decode_state(state)
        roles = parse_state_roles(parsed)
        assignments = parse_state_assignments(parsed)
        with self._lock:
            if replace:
                validated_roles = roles
                validated_assignments = assignments
            else:
                merged_roles = {role.id: role for role in self.policy.list_roles()}
                for role in roles:
                    if role.id in merged_roles:
                        raise StateImportError(
                            f"Role {role.id!r} already exists",
                            reason="duplicate_role",
                            field="roles",
                        )
                    merged_roles[role.id] = role
                validated_roles = tuple(merged_roles.values())
                existing_keys = {
                    (
                        item.subject_id,
                        item.tenant_id,
                        item.workspace_id or "",
                        item.role_id,
                    )
                    for item in self.store.list_assignments()
                }
                for assignment in assignments:
                    key = (
                        assignment.subject_id,
                        assignment.tenant_id,
                        assignment.workspace_id or "",
                        assignment.role_id,
                    )
                    if key in existing_keys:
                        raise StateImportError(
                            "Duplicate role assignment in import",
                            reason="duplicate_assignment",
                            field="assignments",
                        )
                    existing_keys.add(key)
                validated_assignments = tuple(self.store.list_assignments()) + assignments
            validator = PolicyEngine(
                max_depth=self.policy.max_depth,
                clock=lambda: self.policy.now(),
            )
            try:
                validator.register_roles(validated_roles)
                for assignment in validated_assignments:
                    if validator.get_role(assignment.role_id) is None:
                        raise UnknownRoleError(assignment.role_id, operation="import")
                    validator.store.save_assignment(assignment)
            except Exception as exc:
                raise StateImportError(
                    "RBAC state failed validation",
                    reason="validation_failed",
                    cause=exc,
                ) from exc
            self.store.replace_roles(validated_roles)
            self.store.replace_assignments(validated_assignments)


__all__ = ["RbacService", "default_role_definitions"]
