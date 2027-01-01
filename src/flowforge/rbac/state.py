"""JSON-compatible RBAC state encoding and validation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .errors import RbacValidationError, StateImportError
from .models import Role, RoleAssignment, ensure_utc

STATE_SCHEMA_VERSION = 1


def _parse_timestamp(value: object, field_name: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise RbacValidationError(
            f"{field_name} must be an ISO-8601 timestamp string",
            field=field_name,
            reason="invalid_datetime",
        )
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise RbacValidationError(
            f"{field_name} is not a valid ISO-8601 timestamp",
            field=field_name,
            reason="invalid_datetime",
        ) from exc
    return ensure_utc(parsed, field_name=field_name)


def decode_state(
    state: Mapping[str, Any] | str | bytes | bytearray,
) -> Mapping[str, Any]:
    """Decode and sanity-check a state payload."""

    if isinstance(state, Mapping):
        return state
    if isinstance(state, (bytes, bytearray)):
        try:
            state = state.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StateImportError(
                "RBAC state must be UTF-8 JSON",
                reason="invalid_encoding",
                cause=exc,
            ) from exc
    if isinstance(state, str):
        try:
            decoded = json.loads(state)
        except json.JSONDecodeError as exc:
            raise StateImportError(
                "RBAC state is not valid JSON",
                reason="invalid_json",
                cause=exc,
            ) from exc
        if not isinstance(decoded, Mapping):
            raise StateImportError(
                "RBAC state root must be an object",
                reason="invalid_root",
            )
        return decoded
    raise StateImportError(
        "RBAC state must be a mapping or JSON string",
        reason="invalid_type",
    )


def parse_state_roles(parsed: Mapping[str, Any]) -> tuple[Role, ...]:
    """Validate and reconstruct roles from decoded state."""

    version = parsed.get("schema_version", STATE_SCHEMA_VERSION)
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version != STATE_SCHEMA_VERSION
    ):
        raise StateImportError(
            "Unsupported RBAC state schema version",
            reason="unsupported_version",
            field="schema_version",
        )
    raw_roles = parsed.get("roles")
    if not isinstance(raw_roles, list):
        raise StateImportError(
            "RBAC state must contain a roles list",
            reason="invalid_roles",
            field="roles",
        )
    roles: list[Role] = []
    seen: set[str] = set()
    allowed = {
        "id",
        "name",
        "permissions",
        "denied_permissions",
        "parent_role_ids",
        "description",
        "system",
    }
    for index, raw in enumerate(raw_roles):
        if not isinstance(raw, Mapping):
            raise StateImportError(
                f"Role at index {index} must be an object",
                reason="invalid_role",
                field="roles",
            )
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise StateImportError(
                f"Unknown role field {unknown[0]!r}",
                reason="unknown_field",
                field="roles",
            )
        permissions = raw.get("permissions")
        denied = raw.get("denied_permissions", [])
        parents = raw.get("parent_role_ids", [])
        if not isinstance(permissions, list) or not all(
            isinstance(item, str) for item in permissions
        ):
            raise StateImportError(
                "Role permissions must be a list of strings",
                reason="invalid_permissions",
                field="roles",
            )
        if not isinstance(denied, list) or not all(isinstance(item, str) for item in denied):
            raise StateImportError(
                "Role denied_permissions must be a list of strings",
                reason="invalid_permissions",
                field="roles",
            )
        if not isinstance(parents, list) or not all(isinstance(item, str) for item in parents):
            raise StateImportError(
                "Role parent_role_ids must be a list of strings",
                reason="invalid_parents",
                field="roles",
            )
        try:
            role = Role(
                id=raw.get("id"),  # type: ignore[arg-type]
                name=raw.get("name"),  # type: ignore[arg-type]
                permissions=frozenset(permissions),
                parent_role_ids=frozenset(parents),
                description=raw.get("description", ""),
                system=raw.get("system", False),
                denied_permissions=frozenset(denied),
            )
        except Exception as exc:
            raise StateImportError(
                f"Invalid role at index {index}",
                reason="invalid_role",
                field="roles",
                cause=exc,
            ) from exc
        if role.id in seen:
            raise StateImportError(
                f"Duplicate role id {role.id!r}",
                reason="duplicate_role",
                field="roles",
            )
        seen.add(role.id)
        roles.append(role)
    return tuple(roles)


def parse_state_assignments(
    parsed: Mapping[str, Any],
) -> tuple[RoleAssignment, ...]:
    """Validate and reconstruct assignments from decoded state."""

    raw_assignments = parsed.get("assignments")
    if not isinstance(raw_assignments, list):
        raise StateImportError(
            "RBAC state must contain an assignments list",
            reason="invalid_assignments",
            field="assignments",
        )
    assignments: list[RoleAssignment] = []
    seen: set[tuple[str, str, str, str]] = set()
    allowed = {
        "subject_id",
        "role_id",
        "tenant_id",
        "workspace_id",
        "granted_by",
        "granted_at",
        "expires_at",
    }
    for index, raw in enumerate(raw_assignments):
        if not isinstance(raw, Mapping):
            raise StateImportError(
                f"Assignment at index {index} must be an object",
                reason="invalid_assignment",
                field="assignments",
            )
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise StateImportError(
                f"Unknown assignment field {unknown[0]!r}",
                reason="unknown_field",
                field="assignments",
            )
        try:
            granted_at = _parse_timestamp(raw.get("granted_at"), "granted_at")
            raw_expiry = raw.get("expires_at")
            expires_at = (
                None if raw_expiry is None else _parse_timestamp(raw_expiry, "expires_at")
            )
            assignment = RoleAssignment(
                subject_id=raw.get("subject_id"),  # type: ignore[arg-type]
                role_id=raw.get("role_id"),  # type: ignore[arg-type]
                tenant_id=raw.get("tenant_id"),  # type: ignore[arg-type]
                workspace_id=raw.get("workspace_id"),  # type: ignore[arg-type]
                granted_by=raw.get("granted_by"),  # type: ignore[arg-type]
                granted_at=granted_at,
                expires_at=expires_at,
            )
        except Exception as exc:
            raise StateImportError(
                f"Invalid assignment at index {index}",
                reason="invalid_assignment",
                field="assignments",
                cause=exc,
            ) from exc
        key = (
            assignment.subject_id,
            assignment.tenant_id,
            assignment.workspace_id or "",
            assignment.role_id,
        )
        if key in seen:
            raise StateImportError(
                "Duplicate role assignment in import",
                reason="duplicate_assignment",
                field="assignments",
            )
        seen.add(key)
        assignments.append(assignment)
    return tuple(assignments)


__all__ = [
    "STATE_SCHEMA_VERSION",
    "decode_state",
    "parse_state_assignments",
    "parse_state_roles",
]
