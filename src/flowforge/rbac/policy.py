"""Role inheritance resolution, policy evaluation, and decision traces."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime

from .errors import (
    AssignmentExpiredError,
    AssignmentNotFoundError,
    DuplicateRoleError,
    RbacValidationError,
    RoleCycleError,
    RoleDepthExceededError,
    UnknownRoleError,
)
from .models import (
    AccessDecision,
    AccessRequest,
    Permission,
    Role,
    RoleAssignment,
    coerce_permission,
    ensure_utc,
    utc_now,
    validate_identifier,
)
from .store import InMemoryRbacStore, assignment_key

MAX_ROLE_DEPTH = 32


class PolicyEngine:
    """Evaluate RBAC requests using inheritance and deny-overrides-allow.

    Explicit denies are represented by ``!``-prefixed entries in
    ``Role.permissions`` or by ``Role.denied_permissions``. A deny match always
    wins over any number of allow matches. Owner-only permissions use the
    ``:own`` suffix and require the caller to equal ``resource_owner_id``.
    """

    def __init__(
        self,
        *,
        store: InMemoryRbacStore | None = None,
        clock: Callable[[], datetime] | None = None,
        max_depth: int = MAX_ROLE_DEPTH,
        roles: Iterable[Role] = (),
        assignments: Iterable[RoleAssignment] = (),
    ) -> None:
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
            raise RbacValidationError(
                "max_depth must be a non-negative integer",
                field="max_depth",
                reason="invalid_max_depth",
            )
        self._store = store if store is not None else InMemoryRbacStore()
        self._clock = clock if clock is not None else utc_now
        self.max_depth = max_depth
        if not callable(self._clock):
            raise RbacValidationError(
                "clock must be callable",
                field="clock",
                reason="invalid_type",
            )
        role_items = tuple(roles)
        if role_items:
            self.register_roles(role_items)
        for assignment in assignments:
            if not isinstance(assignment, RoleAssignment):
                raise RbacValidationError(
                    "assignments must contain RoleAssignment values",
                    field="assignments",
                    reason="invalid_type",
                )
            self.add_assignment(assignment)

    @property
    def store(self) -> InMemoryRbacStore:
        """Return the backing in-memory store."""

        return self._store

    def now(self) -> datetime:
        """Return the current clock value normalized to UTC."""

        return ensure_utc(self._clock(), field_name="clock")

    def register_role(self, role: Role) -> Role:
        """Register one role after validating its inheritance graph."""

        if not isinstance(role, Role):
            raise RbacValidationError(
                "role must be a Role",
                field="role",
                reason="invalid_type",
            )
        if self._store.get_role(role.id) is not None:
            raise DuplicateRoleError(role.id)
        combined = {item.id: item for item in self._store.list_roles()}
        combined[role.id] = role
        self._validate_graph(combined)
        self._store.save_role(role)
        return role

    def register_roles(self, roles: Iterable[Role]) -> tuple[Role, ...]:
        """Atomically register a batch of roles."""

        items = tuple(roles)
        combined = {item.id: item for item in self._store.list_roles()}
        for role in items:
            if not isinstance(role, Role):
                raise RbacValidationError(
                    "roles must contain Role values",
                    field="roles",
                    reason="invalid_type",
                )
            if role.id in combined:
                raise DuplicateRoleError(role.id)
            combined[role.id] = role
        self._validate_graph(combined)
        for role in items:
            self._store.save_role(role)
        return items

    def replace_roles(self, roles: Iterable[Role]) -> tuple[Role, ...]:
        """Atomically replace all roles while retaining assignments."""

        items = tuple(roles)
        combined: dict[str, Role] = {}
        for role in items:
            if not isinstance(role, Role):
                raise RbacValidationError(
                    "roles must contain Role values",
                    field="roles",
                    reason="invalid_type",
                )
            if role.id in combined:
                raise DuplicateRoleError(role.id)
            combined[role.id] = role
        self._validate_graph(combined)
        self._store.replace_roles(items)
        return items

    def get_role(self, role_id: str) -> Role | None:
        """Return a registered role, or ``None``."""

        return self._store.get_role(role_id)

    def require_role(self, role_id: str) -> Role:
        """Return a registered role or raise :class:`UnknownRoleError`."""

        role = self._store.get_role(role_id)
        if role is None:
            raise UnknownRoleError(role_id, operation="lookup")
        return role

    def list_roles(self) -> tuple[Role, ...]:
        """Return all roles sorted by identifier."""

        return self._store.list_roles()

    def validate_inheritance(self) -> None:
        """Validate all role references, cycles, and the depth limit."""

        self._validate_graph({role.id: role for role in self._store.list_roles()})

    def resolve_role(self, role_id: str) -> tuple[Role, ...]:
        """Return *role_id* and its transitive parents in deterministic order."""

        if self._store.get_role(role_id) is None:
            raise UnknownRoleError(role_id, operation="resolve")
        roles = {role.id: role for role in self._store.list_roles()}
        self._validate_graph(roles)
        resolved: list[Role] = []
        seen: set[str] = set()

        def collect(current_id: str) -> None:
            if current_id in seen:
                return
            role = roles[current_id]
            seen.add(current_id)
            resolved.append(role)
            for parent_id in sorted(role.parent_role_ids):
                collect(parent_id)

        collect(role_id)
        return tuple(resolved)

    def transitive_roles(self, role_id: str) -> frozenset[str]:
        """Return the full role closure including *role_id* itself."""

        return frozenset(role.id for role in self.resolve_role(role_id))

    def _validate_graph(self, roles: dict[str, Role]) -> None:
        states: dict[str, int] = {}
        depths: dict[str, int] = {}
        deepest_chains: dict[str, list[str]] = {}

        def visit(role_id: str, trail: list[str]) -> None:
            state = states.get(role_id, 0)
            if state == 1:
                start = trail.index(role_id)
                cycle = trail[start:] + [role_id]
                raise RoleCycleError(role_id, cycle=cycle)
            if state == 2:
                return
            role = roles.get(role_id)
            if role is None:
                if trail:
                    raise UnknownRoleError(
                        role_id,
                        parent_of=trail[-1],
                        operation="resolve_parent",
                    )
                raise UnknownRoleError(role_id)
            states[role_id] = 1
            trail.append(role_id)
            deepest = 0
            deepest_chain = [role_id]
            for parent_id in sorted(role.parent_role_ids):
                if parent_id not in roles:
                    raise UnknownRoleError(
                        parent_id,
                        parent_of=role_id,
                        operation="resolve_parent",
                    )
                visit(parent_id, trail)
                candidate = depths[parent_id] + 1
                if candidate > deepest:
                    deepest = candidate
                    deepest_chain = [role_id, *deepest_chains[parent_id]]
            depths[role_id] = deepest
            deepest_chains[role_id] = deepest_chain
            if deepest > self.max_depth:
                raise RoleDepthExceededError(
                    role_id,
                    max_depth=self.max_depth,
                    chain=deepest_chain,
                )
            trail.pop()
            states[role_id] = 2

        for role_id in sorted(roles):
            visit(role_id, [])

    def add_assignment(self, assignment: RoleAssignment) -> RoleAssignment:
        """Persist a new role assignment after validating its references."""

        if not isinstance(assignment, RoleAssignment):
            raise RbacValidationError(
                "assignment must be a RoleAssignment",
                field="assignment",
                reason="invalid_type",
            )
        if self._store.get_role(assignment.role_id) is None:
            raise UnknownRoleError(assignment.role_id, operation="assign")
        self._store.save_assignment(assignment)
        return assignment

    def assign_role(self, assignment: RoleAssignment) -> RoleAssignment:
        """Alias for :meth:`add_assignment`."""

        return self.add_assignment(assignment)

    def revoke_assignment(
        self,
        *,
        subject_id: str,
        role_id: str,
        tenant_id: str,
        workspace_id: str | None = None,
    ) -> RoleAssignment:
        """Remove and return an assignment, or raise if it does not exist."""

        removed = self._store.delete_assignment(
            subject_id=subject_id,
            role_id=role_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
        if removed is None:
            raise AssignmentNotFoundError(
                subject_id=subject_id,
                role_id=role_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
            )
        return removed

    def get_assignment(
        self,
        *,
        subject_id: str,
        role_id: str,
        tenant_id: str,
        workspace_id: str | None = None,
    ) -> RoleAssignment | None:
        """Return one assignment by subject, role, and scope."""

        return self._store.get_assignment(
            subject_id=subject_id,
            role_id=role_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )

    def require_active_assignment(
        self,
        *,
        subject_id: str,
        role_id: str,
        tenant_id: str,
        workspace_id: str | None = None,
        now: datetime | None = None,
    ) -> RoleAssignment:
        """Return an assignment or raise not-found / expired errors."""

        assignment = self.get_assignment(
            subject_id=subject_id,
            role_id=role_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
        if assignment is None:
            raise AssignmentNotFoundError(
                subject_id=subject_id,
                role_id=role_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
            )
        instant = ensure_utc(now if now is not None else self.now(), field_name="now")
        if not assignment.is_active(instant):
            raise AssignmentExpiredError(
                subject_id=assignment.subject_id,
                role_id=assignment.role_id,
                tenant_id=assignment.tenant_id,
                workspace_id=assignment.workspace_id,
                expires_at=assignment.expires_at,  # type: ignore[arg-type]
            )
        return assignment

    def list_assignments(
        self,
        *,
        subject_id: str | None = None,
        tenant_id: str | None = None,
        workspace_id: str | None = None,
        include_expired: bool = True,
        now: datetime | None = None,
    ) -> tuple[RoleAssignment, ...]:
        """Return assignments filtered by subject, tenant, and workspace."""

        if subject_id is not None:
            validate_identifier(subject_id, field_name="subject_id")
        if tenant_id is not None:
            validate_identifier(tenant_id, field_name="tenant_id")
        if workspace_id is not None:
            validate_identifier(workspace_id, field_name="workspace_id")
        instant = None
        if not include_expired:
            instant = ensure_utc(now if now is not None else self.now(), field_name="now")
        result: list[RoleAssignment] = []
        for assignment in self._store.list_assignments():
            if subject_id is not None and assignment.subject_id != subject_id:
                continue
            if tenant_id is not None and assignment.tenant_id != tenant_id:
                continue
            if workspace_id is not None and assignment.workspace_id != workspace_id:
                continue
            if instant is not None and not assignment.is_active(instant):
                continue
            result.append(assignment)
        return tuple(result)

    def explain(
        self,
        request: AccessRequest,
        *,
        now: datetime | None = None,
    ) -> AccessDecision:
        """Evaluate *request* and return the complete decision trace."""

        if not isinstance(request, AccessRequest):
            raise RbacValidationError(
                "request must be an AccessRequest",
                field="request",
                reason="invalid_type",
            )
        instant = ensure_utc(now if now is not None else self.now(), field_name="now")
        requested = coerce_permission(request.permission)
        trace: list[str] = []
        allow_matches: list[str] = []
        deny_matches: list[str] = []
        applicable = 0
        active_count = 0
        expired_count = 0

        context_scope_error = self._context_scope_error(request, trace)
        for assignment in self._store.list_assignments():
            if assignment.subject_id != request.subject_id:
                continue
            if assignment.tenant_id != request.tenant_id:
                continue
            if assignment.workspace_id is not None and request.workspace_id is None:
                trace.append(
                    f"assignment {assignment.role_id!r} skipped: workspace-scoped "
                    f"to {assignment.workspace_id!r}, request has no workspace"
                )
                continue
            if (
                assignment.workspace_id is not None
                and assignment.workspace_id != request.workspace_id
            ):
                trace.append(
                    f"assignment {assignment.role_id!r} skipped: workspace scope "
                    f"{assignment.workspace_id!r} != {request.workspace_id!r}"
                )
                continue
            applicable += 1
            scope_text = assignment.workspace_id or "*"
            if not assignment.is_active(instant):
                expired_count += 1
                trace.append(
                    f"assignment {assignment.role_id!r} scope={scope_text} expired: "
                    f"expires_at={assignment.expires_at.isoformat()} <= now={instant.isoformat()}"
                )
                continue
            active_count += 1
            trace.append(
                f"assignment {assignment.role_id!r} scope={scope_text} active "
                f"granted_by={assignment.granted_by!r}"
            )
            try:
                chain = self.resolve_role(assignment.role_id)
            except UnknownRoleError as exc:
                raise UnknownRoleError(
                    exc.role_id,
                    parent_of=exc.parent_of,
                    operation="evaluate",
                ) from exc
            for depth, role in enumerate(chain):
                origin = "direct" if depth == 0 else f"inherited from {assignment.role_id!r}"
                trace.append(f"role {role.id!r} considered ({origin})")
                for permission in sorted(role.permissions, key=lambda item: item.value):
                    self._trace_permission(
                        trace,
                        allow_matches,
                        role=role,
                        permission=permission,
                        requested=requested,
                        request=request,
                        effect="allow",
                    )
                for permission in sorted(
                    role.denied_permissions,
                    key=lambda item: item.value,
                ):
                    self._trace_permission(
                        trace,
                        deny_matches,
                        role=role,
                        permission=permission,
                        requested=requested,
                        request=request,
                        effect="deny",
                    )

        if context_scope_error is not None:
            trace.append(f"decision denied: {context_scope_error}")
            return AccessDecision(False, tuple(trace), context_scope_error, instant)
        if requested.own_only and not request.is_resource_owner:
            reason = (
                f"owner-only permission {requested.value!r} requires subject "
                f"{request.subject_id!r} to own the resource"
            )
            trace.append(f"decision denied: {reason}")
            return AccessDecision(False, tuple(trace), reason, instant)
        if deny_matches:
            reason = "explicit deny overrides allow: " + deny_matches[0]
            trace.append(f"decision denied: {reason}")
            return AccessDecision(False, tuple(trace), reason, instant)
        if allow_matches:
            reason = f"allowed by {allow_matches[0]}"
            trace.append(f"decision allowed: {reason}")
            return AccessDecision(True, tuple(trace), reason, instant)
        if applicable == 0:
            reason = (
                f"no role assignments for subject {request.subject_id!r} "
                f"in tenant {request.tenant_id!r}"
            )
        elif expired_count and not active_count:
            reason = "all matching role assignments are expired"
        else:
            reason = (
                f"no active role grants permission {requested.value!r} "
                f"for subject {request.subject_id!r}"
            )
        trace.append(f"decision denied: {reason}")
        return AccessDecision(False, tuple(trace), reason, instant)

    def check(
        self,
        request: AccessRequest,
        *,
        now: datetime | None = None,
    ) -> AccessDecision:
        """Convenience alias for :meth:`explain` returning a decision."""

        return self.explain(request, now=now)

    def effective_permissions(
        self,
        subject_id: str,
        tenant_id: str,
        now: datetime | None = None,
        *,
        workspace_id: str | None = None,
    ) -> frozenset[Permission]:
        """Return active allow grants after role inheritance and deny filtering.

        Wildcard grants remain represented as wildcard permissions when no
        deny fully covers them. :meth:`check` is the authoritative evaluator
        for intersections between wildcard grants and explicit denies.
        """

        validate_identifier(subject_id, field_name="subject_id")
        validate_identifier(tenant_id, field_name="tenant_id")
        if workspace_id is not None:
            validate_identifier(workspace_id, field_name="workspace_id")
        instant = ensure_utc(now if now is not None else self.now(), field_name="now")
        allows: set[Permission] = set()
        denies: set[Permission] = set()
        for assignment in self._store.list_assignments():
            if assignment.subject_id != subject_id:
                continue
            if assignment.tenant_id != tenant_id:
                continue
            if assignment.workspace_id is not None and assignment.workspace_id != workspace_id:
                continue
            if not assignment.is_active(instant):
                continue
            for role in self.resolve_role(assignment.role_id):
                allows.update(role.permissions)
                denies.update(role.denied_permissions)
        return frozenset(
            permission
            for permission in allows
            if not any(deny.matches(permission) for deny in denies)
        )

    @staticmethod
    def _context_scope_error(
        request: AccessRequest,
        trace: list[str],
    ) -> str | None:
        context_tenant = request.context.get("tenant_id")
        if context_tenant is not None and context_tenant != request.tenant_id:
            message = "context tenant scope does not match request tenant"
            trace.append(
                f"context tenant_id={context_tenant!r} != request tenant_id={request.tenant_id!r}"
            )
            return message
        context_workspace = request.context.get("workspace_id")
        if (
            context_workspace is not None
            and request.workspace_id is not None
            and context_workspace != request.workspace_id
        ):
            message = "context workspace scope does not match request workspace"
            trace.append(
                f"context workspace_id={context_workspace!r} != request workspace_id="
                f"{request.workspace_id!r}"
            )
            return message
        return None

    @staticmethod
    def _trace_permission(
        trace: list[str],
        matches: list[str],
        *,
        role: Role,
        permission: Permission,
        requested: Permission,
        request: AccessRequest,
        effect: str,
    ) -> None:
        marker = "!" if effect == "deny" else ""
        label = f"{marker}{permission.value}"
        if not permission.matches(requested):
            trace.append(
                f"role {role.id!r} permission {label!r} did not match {requested.value!r}"
            )
            return
        if (permission.own_only or requested.own_only) and not request.is_resource_owner:
            trace.append(
                f"role {role.id!r} permission {label!r} matched {requested.value!r} "
                "but failed owner-only condition"
            )
            return
        detail = (
            f"role={role.id!r} permission={label!r} requested={requested.value!r}"
        )
        if effect == "deny":
            trace.append(f"role {role.id!r} permission {label!r}: explicit deny matched")
        else:
            trace.append(f"role {role.id!r} permission {label!r}: allow matched")
        matches.append(detail)

    def export_assignments(self) -> list[dict[str, object]]:
        """Return assignments as JSON-compatible dictionaries."""

        return [assignment.to_dict() for assignment in self._store.list_assignments()]


__all__ = [
    "MAX_ROLE_DEPTH",
    "InMemoryRbacStore",
    "PolicyEngine",
    "assignment_key",
]
