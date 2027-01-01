"""Built-in FlowForge RBAC role definitions."""

from __future__ import annotations

from .models import Permission, Role

_VIEWER_PERMISSIONS = (
    "workspace:read",
    "member:read",
    "workflow:read",
    "run:read",
    "template:read",
    "schedule:read",
    "webhook:read",
)
_EDITOR_PERMISSIONS = (
    "workflow:write",
    "workflow:execute",
    "run:execute",
    "run:cancel",
    "schedule:write",
    "webhook:write",
    "template:write",
)
_ADMIN_PERMISSIONS = (
    "workflow:delete",
    "workspace:write",
    "member:write",
    "credential:read",
    "credential:write",
    "plugin:read",
    "plugin:write",
)
_OWNER_PERMISSIONS = (
    "workspace:delete",
    "plugin:install",
    "*:*",
)


def default_role_definitions() -> tuple[Role, ...]:
    """Build the four built-in FlowForge roles.

    They form a linear inheritance chain:
    ``viewer`` -> ``editor`` -> ``admin`` -> ``owner``. The owner also carries
    ``*:*`` so newly introduced platform permissions are immediately available
    to workspace owners.
    """

    viewer = Role(
        id="viewer",
        name="Viewer",
        permissions=frozenset(Permission(item) for item in _VIEWER_PERMISSIONS),
        description="Read access to workspace resources.",
        system=True,
    )
    editor = Role(
        id="editor",
        name="Editor",
        permissions=frozenset(Permission(item) for item in _EDITOR_PERMISSIONS),
        parent_role_ids=frozenset({"viewer"}),
        description="Create, edit, and execute workspace resources.",
        system=True,
    )
    admin = Role(
        id="admin",
        name="Administrator",
        permissions=frozenset(Permission(item) for item in _ADMIN_PERMISSIONS),
        parent_role_ids=frozenset({"editor"}),
        description="Manage members, credentials, and workspace settings.",
        system=True,
    )
    owner = Role(
        id="owner",
        name="Owner",
        permissions=frozenset(Permission(item) for item in _OWNER_PERMISSIONS),
        parent_role_ids=frozenset({"admin"}),
        description="Full control, including workspace deletion.",
        system=True,
    )
    return (viewer, editor, admin, owner)


__all__ = ["default_role_definitions"]
