"""Immutable RBAC value objects, roles, assignments, and access decisions."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import InvalidPermissionError, RbacValidationError

MAX_PERMISSION_LENGTH = 128
MAX_ROLE_ID_LENGTH = 64
MAX_ROLE_NAME_LENGTH = 128
MAX_DESCRIPTION_LENGTH = 1_000

_SEGMENT_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")
_ROLE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/+\-]{0,127}$")
_CONTROL_CHARACTERS = frozenset(chr(code) for code in range(32)) | {"\x7f"}


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def ensure_utc(value: object, *, field_name: str) -> datetime:
    """Validate a datetime and normalize it to timezone-aware UTC."""

    if not isinstance(value, datetime):
        raise RbacValidationError(
            f"{field_name} must be a datetime",
            field=field_name,
            reason="invalid_datetime",
            details={"value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _validate_text(
    value: object,
    *,
    field_name: str,
    max_length: int,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise RbacValidationError(
            f"{field_name} must be a string",
            field=field_name,
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    if not allow_empty and not value.strip():
        raise RbacValidationError(
            f"{field_name} must be a non-empty string",
            field=field_name,
            reason="empty_value",
        )
    if len(value) > max_length:
        raise RbacValidationError(
            f"{field_name} must be at most {max_length} characters",
            field=field_name,
            reason="too_long",
            details={"max_length": max_length, "length": len(value)},
        )
    if any(character in _CONTROL_CHARACTERS for character in value):
        raise RbacValidationError(
            f"{field_name} contains control characters",
            field=field_name,
            reason="control_characters",
        )
    return value


def validate_role_id(value: object) -> str:
    """Validate and return a role identifier."""

    if not isinstance(value, str) or _ROLE_ID_PATTERN.fullmatch(value) is None:
        raise RbacValidationError(
            f"Invalid role id {value!r}",
            field="role_id",
            reason="invalid_role_id",
            details={"role_id": value if isinstance(value, str) else repr(value)},
        )
    return value


def validate_identifier(value: object, *, field_name: str) -> str:
    """Validate and return a subject, tenant, workspace, or principal id."""

    if not isinstance(value, str) or _IDENTIFIER_PATTERN.fullmatch(value) is None:
        raise RbacValidationError(
            f"Invalid {field_name} {value!r}",
            field=field_name,
            reason="invalid_identifier",
            details={field_name: value if isinstance(value, str) else repr(value)},
        )
    return value


@dataclass(frozen=True, slots=True)
class Permission:
    """A parsed ``resource:action`` permission with optional wildcards.

    A trailing ``:own`` segment marks an owner-only permission. For example
    ``workflow:read:own`` grants reads only when the request names the subject
    as the resource owner. A bare ``workflow:*`` grant also covers owner-only
    requests, while ``workflow:*:own`` covers only owner-only requests.
    """

    value: str

    def __post_init__(self) -> None:
        raw = self.value
        if not isinstance(raw, str):
            raise InvalidPermissionError(raw, reason="not_a_string")
        if not raw:
            raise InvalidPermissionError(raw, reason="empty_permission")
        if len(raw) > MAX_PERMISSION_LENGTH:
            raise InvalidPermissionError(raw, reason="too_long")
        if raw != raw.strip():
            raise InvalidPermissionError(raw, reason="whitespace")
        if any(character in _CONTROL_CHARACTERS for character in raw):
            raise InvalidPermissionError(raw, reason="control_characters")
        segments = raw.split(":")
        if any(segment == "" for segment in segments):
            raise InvalidPermissionError(raw, reason="empty_segment")
        if any(segment != segment.lower() for segment in segments):
            raise InvalidPermissionError(raw, reason="must_be_lowercase")
        if len(segments) not in (2, 3):
            raise InvalidPermissionError(raw, reason="expected_resource_action")
        if len(segments) == 3:
            if segments[2] != "own":
                raise InvalidPermissionError(raw, reason="unknown_permission_qualifier")
        for segment in segments[:2]:
            if segment != "*" and _SEGMENT_PATTERN.fullmatch(segment) is None:
                raise InvalidPermissionError(
                    raw,
                    reason="invalid_segment",
                    message=(
                        f"Invalid permission {raw!r}: segment {segment!r} must be "
                        "lowercase alphanumeric with '_' or '-'"
                    ),
                )

    @classmethod
    def parse(cls, value: object) -> Permission:
        """Parse a permission from a string or return an existing value."""

        return coerce_permission(value)

    @property
    def resource(self) -> str:
        """Return the resource segment, or ``*`` for any resource."""

        return self.value.split(":", 1)[0]

    @property
    def action(self) -> str:
        """Return the action segment, or ``*`` for any action."""

        return self.value.split(":", 2)[1]

    @property
    def own_only(self) -> bool:
        """Return whether this permission requires resource ownership."""

        return self.value.endswith(":own") and self.value.count(":") == 2

    @property
    def base(self) -> Permission:
        """Return this permission without the ``:own`` qualifier."""

        if not self.own_only:
            return self
        return Permission(self.value[:-4])

    @property
    def is_wildcard(self) -> bool:
        """Return whether either resource or action is a wildcard."""

        return self.resource == "*" or self.action == "*"

    def matches(self, requested: Permission | str) -> bool:
        """Return whether this grant covers *requested*."""

        other = coerce_permission(requested)
        if self.resource != "*" and self.resource != other.resource:
            return False
        if self.action != "*" and self.action != other.action:
            return False
        if self.own_only and not other.own_only:
            return False
        return True

    covers = matches

    def __str__(self) -> str:
        return self.value


def coerce_permission(value: object) -> Permission:
    """Validate and coerce a permission value."""

    if isinstance(value, Permission):
        return value
    if isinstance(value, str):
        return Permission(value)
    raise InvalidPermissionError(value, reason="not_a_string")


def coerce_permission_set(
    values: object,
    *,
    field_name: str,
) -> frozenset[Permission]:
    """Validate an iterable of positive permissions."""

    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Iterable):
        raise InvalidPermissionError(
            values,
            reason="not_an_iterable",
            message=f"{field_name} must be an iterable of permissions",
        )
    return frozenset(coerce_permission(value) for value in values)


@dataclass(frozen=True, slots=True)
class Role:
    """An immutable named permission set with optional inheritance and denies."""

    id: str
    name: str
    permissions: frozenset[Permission] = frozenset()
    parent_role_ids: frozenset[str] = frozenset()
    description: str = ""
    system: bool = False
    denied_permissions: frozenset[Permission] = frozenset()

    def __post_init__(self) -> None:
        role_id = validate_role_id(self.id)
        name = _validate_text(
            self.name,
            field_name="Role.name",
            max_length=MAX_ROLE_NAME_LENGTH,
        )
        description = _validate_text(
            self.description,
            field_name="Role.description",
            max_length=MAX_DESCRIPTION_LENGTH,
            allow_empty=True,
        )
        if not isinstance(self.system, bool):
            raise RbacValidationError(
                "Role.system must be a boolean",
                field="Role.system",
                reason="invalid_type",
            )
        if isinstance(self.permissions, (str, bytes, bytearray)) or not isinstance(
            self.permissions, Iterable
        ):
            raise InvalidPermissionError(
                self.permissions,
                reason="not_an_iterable",
                message="Role.permissions must be an iterable of permissions",
            )
        allowed: set[Permission] = set()
        denied: set[Permission] = set()
        for raw in self.permissions:
            if isinstance(raw, str) and raw.startswith("!"):
                denied.add(Permission(raw[1:]))
            else:
                allowed.add(coerce_permission(raw))
        explicit_denied = coerce_permission_set(
            self.denied_permissions,
            field_name="Role.denied_permissions",
        )
        denied.update(explicit_denied)
        if isinstance(self.parent_role_ids, (str, bytes, bytearray)) or not isinstance(
            self.parent_role_ids, Iterable
        ):
            raise RbacValidationError(
                "Role.parent_role_ids must be an iterable of role ids",
                field="Role.parent_role_ids",
                reason="invalid_type",
            )
        parents = frozenset(validate_role_id(parent) for parent in self.parent_role_ids)
        if role_id in parents:
            raise RbacValidationError(
                f"Role {role_id!r} cannot inherit from itself",
                field="Role.parent_role_ids",
                reason="self_inheritance",
            )
        object.__setattr__(self, "id", role_id)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "permissions", frozenset(allowed))
        object.__setattr__(self, "denied_permissions", frozenset(denied))
        object.__setattr__(self, "parent_role_ids", parents)

    @property
    def parent_ids(self) -> frozenset[str]:
        """Alias for :attr:`parent_role_ids`."""

        return self.parent_role_ids

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic JSON-compatible representation."""

        return {
            "id": self.id,
            "name": self.name,
            "permissions": sorted(permission.value for permission in self.permissions),
            "denied_permissions": sorted(
                permission.value for permission in self.denied_permissions
            ),
            "parent_role_ids": sorted(self.parent_role_ids),
            "description": self.description,
            "system": self.system,
        }


@dataclass(frozen=True, slots=True)
class RoleAssignment:
    """An immutable role grant within a tenant and optional workspace scope."""

    subject_id: str
    role_id: str
    tenant_id: str
    granted_by: str
    granted_at: datetime = field(default_factory=utc_now)
    expires_at: datetime | None = None
    workspace_id: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.subject_id, field_name="subject_id")
        validate_role_id(self.role_id)
        validate_identifier(self.tenant_id, field_name="tenant_id")
        validate_identifier(self.granted_by, field_name="granted_by")
        granted_at = ensure_utc(self.granted_at, field_name="RoleAssignment.granted_at")
        expires_at: datetime | None = None
        if self.expires_at is not None:
            expires_at = ensure_utc(self.expires_at, field_name="RoleAssignment.expires_at")
            if expires_at < granted_at:
                raise RbacValidationError(
                    "RoleAssignment.expires_at cannot precede granted_at",
                    field="RoleAssignment.expires_at",
                    reason="expires_before_granted",
                )
        workspace_id: str | None = None
        if self.workspace_id is not None:
            workspace_id = validate_identifier(self.workspace_id, field_name="workspace_id")
        object.__setattr__(self, "granted_at", granted_at)
        object.__setattr__(self, "expires_at", expires_at)
        object.__setattr__(self, "workspace_id", workspace_id)

    @property
    def scope_key(self) -> tuple[str, str, str | None]:
        """Return the tenant/workspace scope key for this assignment."""

        return (self.tenant_id, self.workspace_id or "", self.subject_id)

    def is_expired(self, now: datetime) -> bool:
        """Return whether the assignment is expired at *now* (exclusive bound)."""

        instant = ensure_utc(now, field_name="now")
        return self.expires_at is not None and instant >= self.expires_at

    def is_active(self, now: datetime) -> bool:
        """Return whether the assignment is active at *now*.

        Expiry is exclusive: an assignment is inactive at the exact expiry
        instant and at every later instant.
        """

        return not self.is_expired(now)

    def matches_scope(self, tenant_id: str, workspace_id: str | None = None) -> bool:
        """Return whether this assignment applies to the requested scope."""

        if self.tenant_id != tenant_id:
            return False
        return self.workspace_id is None or self.workspace_id == workspace_id

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic JSON-compatible representation."""

        return {
            "subject_id": self.subject_id,
            "role_id": self.role_id,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "granted_by": self.granted_by,
            "granted_at": self.granted_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }


class PolicyEffect(StrEnum):
    """Effect contributed by a matched policy rule."""

    ALLOW = "allow"
    DENY = "deny"


def _freeze_context(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze_context(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_context(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_context(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class AccessRequest:
    """An authorization question evaluated by the policy engine."""

    subject_id: str
    permission: Permission | str
    tenant_id: str
    resource_owner_id: str | None = None
    context: Mapping[str, Any] = field(default_factory=dict)
    workspace_id: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.subject_id, field_name="subject_id")
        validate_identifier(self.tenant_id, field_name="tenant_id")
        if self.resource_owner_id is not None:
            validate_identifier(self.resource_owner_id, field_name="resource_owner_id")
        if self.workspace_id is not None:
            validate_identifier(self.workspace_id, field_name="workspace_id")
        if not isinstance(self.context, Mapping):
            raise RbacValidationError(
                "AccessRequest.context must be a mapping",
                field="AccessRequest.context",
                reason="invalid_type",
            )
        permission = coerce_permission(self.permission)
        frozen_context = _freeze_context(self.context)
        object.__setattr__(self, "permission", permission)
        object.__setattr__(self, "context", frozen_context)

    @property
    def subject(self) -> str:
        """Alias for :attr:`subject_id`."""

        return self.subject_id

    @property
    def is_resource_owner(self) -> bool:
        """Return whether the subject owns the requested resource."""

        return self.resource_owner_id is not None and self.resource_owner_id == self.subject_id

    def context_value(self, key: str, default: Any = None) -> Any:
        """Return one value from the immutable request context."""

        return self.context.get(key, default)


@dataclass(frozen=True, slots=True)
class AccessDecision:
    """The deterministic outcome and explanation for one access request."""

    allowed: bool
    matched_rules: tuple[str, ...]
    reason: str
    evaluated_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise RbacValidationError(
                "AccessDecision.allowed must be a boolean",
                field="AccessDecision.allowed",
                reason="invalid_type",
            )
        if isinstance(self.matched_rules, (str, bytes, bytearray)) or not isinstance(
            self.matched_rules, Iterable
        ):
            raise RbacValidationError(
                "AccessDecision.matched_rules must be an iterable of strings",
                field="AccessDecision.matched_rules",
                reason="invalid_type",
            )
        rules = tuple(self.matched_rules)
        if any(not isinstance(rule, str) for rule in rules):
            raise RbacValidationError(
                "AccessDecision.matched_rules must contain strings",
                field="AccessDecision.matched_rules",
                reason="invalid_type",
            )
        reason = _validate_text(
            self.reason,
            field_name="AccessDecision.reason",
            max_length=500,
        )
        evaluated_at = ensure_utc(self.evaluated_at, field_name="AccessDecision.evaluated_at")
        object.__setattr__(self, "matched_rules", rules)
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "evaluated_at", evaluated_at)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible decision representation."""

        return {
            "allowed": self.allowed,
            "matched_rules": list(self.matched_rules),
            "reason": self.reason,
            "evaluated_at": self.evaluated_at.isoformat(),
        }


__all__ = [
    "MAX_DESCRIPTION_LENGTH",
    "MAX_PERMISSION_LENGTH",
    "MAX_ROLE_ID_LENGTH",
    "MAX_ROLE_NAME_LENGTH",
    "AccessDecision",
    "AccessRequest",
    "Permission",
    "PolicyEffect",
    "Role",
    "RoleAssignment",
    "coerce_permission",
    "coerce_permission_set",
    "ensure_utc",
    "utc_now",
    "validate_identifier",
    "validate_role_id",
]
