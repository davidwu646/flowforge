"""Standard-library tests for the in-memory RBAC service and state portability."""

from __future__ import annotations

import copy
import json
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.rbac import (
    AccessRequest,
    AssignmentNotFoundError,
    DuplicateAssignmentError,
    DuplicateRoleError,
    InMemoryRbacStore,
    InvalidPermissionError,
    Permission,
    PolicyEngine,
    RbacService,
    RbacValidationError,
    Role,
    RoleAssignment,
    RoleCycleError,
    RoleDepthExceededError,
    RoleInUseError,
    StateImportError,
    SystemRoleError,
    UnknownRoleError,
    default_role_definitions,
)

UTC = timezone.utc
T0 = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


class ServiceRoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.service = RbacService(clock=self.clock)

    def test_create_role_from_fields(self) -> None:
        self.service.create_role("viewer", "Viewer", ["workspace:read"])
        role = self.service.create_role(
            "reviewer",
            "Reviewer",
            ["workflow:read", "workflow:approve"],
            parent_role_ids=["viewer"],
            description="Can review workflows",
        )
        self.assertEqual(role.id, "reviewer")
        self.assertEqual(role.name, "Reviewer")
        self.assertEqual(
            role.permissions,
            frozenset({Permission("workflow:read"), Permission("workflow:approve")}),
        )
        self.assertEqual(role.parent_role_ids, frozenset({"viewer"}))
        self.assertFalse(role.system)
        self.assertEqual(self.service.get_role("reviewer"), role)
        self.assertEqual(self.service.find_role("reviewer"), role)

    def test_create_role_from_model(self) -> None:
        model = Role(id="reviewer", name="Reviewer", permissions=["workflow:read"])
        self.assertEqual(self.service.create_role(model), model)
        self.assertEqual(self.service.list_roles(), (model,))

    def test_create_role_requires_name_for_fields_form(self) -> None:
        with self.assertRaises(RbacValidationError) as context:
            self.service.create_role("reviewer")
        self.assertEqual(context.exception.reason, "missing_name")

    def test_create_role_rejects_string_permissions(self) -> None:
        with self.assertRaises(RbacValidationError):
            self.service.create_role(
                "reviewer",
                "Reviewer",
                "workflow:read",  # type: ignore[arg-type]
            )

    def test_create_role_rejects_string_collection_fields(self) -> None:
        with self.assertRaises(RbacValidationError) as parent:
            self.service.create_role("child", "Child", parent_role_ids="parent")  # type: ignore[arg-type]
        self.assertEqual(parent.exception.field, "parent_role_ids")
        with self.assertRaises(RbacValidationError) as denied:
            self.service.create_role("child", "Child", denied_permissions="workflow:read")  # type: ignore[arg-type]
        self.assertEqual(denied.exception.field, "denied_permissions")

    def test_create_role_rejects_invalid_definition(self) -> None:
        with self.assertRaises(RbacValidationError):
            self.service.create_role("bad id", "Bad")
        with self.assertRaises(InvalidPermissionError):
            self.service.create_role("badperm", "Bad", ["Workflow:read"])

    def test_create_role_rejects_duplicate(self) -> None:
        self.service.create_role("reviewer", "Reviewer")
        with self.assertRaises(DuplicateRoleError):
            self.service.create_role("reviewer", "Reviewer 2")

    def test_create_role_rejects_unknown_parent(self) -> None:
        with self.assertRaises(UnknownRoleError):
            self.service.create_role("child", "Child", parent_role_ids=["missing"])
        self.assertIsNone(self.service.find_role("child"))

    def test_create_role_rejects_cycle(self) -> None:
        self.service.create_role("parent", "Parent")
        self.service.create_role("child", "Child", parent_role_ids=["parent"])
        with self.assertRaises(RoleCycleError):
            self.service.update_role("parent", parent_role_ids=["child"])

    def test_get_unknown_role_raises(self) -> None:
        with self.assertRaises(UnknownRoleError):
            self.service.get_role("missing")
        self.assertIsNone(self.service.find_role("missing"))

    def test_list_roles_sorted(self) -> None:
        self.service.create_role("zeta", "Zeta")
        self.service.create_role("alpha", "Alpha")
        self.assertEqual([role.id for role in self.service.list_roles()], ["alpha", "zeta"])

    def test_update_role_fields(self) -> None:
        self.service.create_role("viewer", "Viewer")
        self.service.create_role("reviewer", "Reviewer", ["workflow:read"])
        updated = self.service.update_role(
            "reviewer",
            name="Senior Reviewer",
            permissions=["workflow:read", "workflow:approve"],
            parent_role_ids=["viewer"],
            description="Updated",
            denied_permissions=["workflow:delete"],
            system=True,
        )
        self.assertEqual(updated.name, "Senior Reviewer")
        self.assertEqual(
            updated.permissions,
            frozenset({Permission("workflow:read"), Permission("workflow:approve")}),
        )
        self.assertEqual(updated.parent_role_ids, frozenset({"viewer"}))
        self.assertEqual(updated.description, "Updated")
        self.assertEqual(updated.denied_permissions, frozenset({Permission("workflow:delete")}))
        self.assertTrue(updated.system)
        self.assertEqual(self.service.get_role("reviewer"), updated)

    def test_update_role_preserves_unspecified_fields(self) -> None:
        original = self.service.create_role(
            "reviewer",
            "Reviewer",
            ["workflow:read"],
            description="Original",
            denied_permissions=["workflow:delete"],
        )
        updated = self.service.update_role("reviewer", name="Renamed")
        self.assertEqual(updated.name, "Renamed")
        self.assertEqual(updated.permissions, original.permissions)
        self.assertEqual(updated.denied_permissions, original.denied_permissions)
        self.assertEqual(updated.description, "Original")

    def test_update_role_from_model(self) -> None:
        self.service.create_role("reviewer", "Reviewer")
        model = Role(id="reviewer", name="Model", permissions=["workflow:read"])
        self.assertEqual(self.service.update_role(model), model)

    def test_update_unknown_role_raises(self) -> None:
        with self.assertRaises(UnknownRoleError):
            self.service.update_role("missing", name="Missing")

    def test_update_role_rejects_invalid_permissions(self) -> None:
        self.service.create_role("reviewer", "Reviewer")
        with self.assertRaises(InvalidPermissionError):
            self.service.update_role("reviewer", permissions=["BAD"])
        self.assertEqual(self.service.get_role("reviewer").permissions, frozenset())

    def test_update_role_rejects_unknown_parent(self) -> None:
        self.service.create_role("reviewer", "Reviewer")
        with self.assertRaises(UnknownRoleError):
            self.service.update_role("reviewer", parent_role_ids=["missing"])
        self.assertEqual(self.service.get_role("reviewer").parent_role_ids, frozenset())

    def test_update_role_rejects_string_collections(self) -> None:
        self.service.create_role("reviewer", "Reviewer")
        with self.assertRaises(RbacValidationError):
            self.service.update_role("reviewer", permissions="workflow:read")  # type: ignore[arg-type]
        with self.assertRaises(RbacValidationError):
            self.service.update_role("reviewer", parent_role_ids="viewer")  # type: ignore[arg-type]
        with self.assertRaises(RbacValidationError):
            self.service.update_role("reviewer", denied_permissions="workflow:delete")  # type: ignore[arg-type]

    def test_delete_custom_role(self) -> None:
        created = self.service.create_role("reviewer", "Reviewer")
        deleted = self.service.delete_role("reviewer")
        self.assertEqual(deleted, created)
        self.assertIsNone(self.service.find_role("reviewer"))

    def test_delete_system_role_rejected(self) -> None:
        system_role = self.service.create_role("protected", "Protected", system=True)
        with self.assertRaises(SystemRoleError) as context:
            self.service.delete_role("protected")
        self.assertEqual(context.exception.role_id, "protected")
        self.assertEqual(context.exception.operation, "delete")
        self.assertEqual(self.service.get_role("protected"), system_role)

    def test_delete_unknown_role_raises(self) -> None:
        with self.assertRaises(UnknownRoleError):
            self.service.delete_role("missing")

    def test_delete_assigned_role_without_force_rejected(self) -> None:
        self.service.create_role("reviewer", "Reviewer")
        self.service.assign_role("alice", "reviewer", "tenant-1")
        with self.assertRaises(RoleInUseError) as context:
            self.service.delete_role("reviewer")
        self.assertEqual(context.exception.assignment_count, 1)
        self.assertIsNotNone(self.service.find_role("reviewer"))
        self.assertEqual(len(self.service.list_assignments()), 1)

    def test_delete_assigned_role_with_force_removes_assignments(self) -> None:
        self.service.create_role("reviewer", "Reviewer")
        self.service.assign_role("alice", "reviewer", "tenant-1")
        self.service.assign_role("bob", "reviewer", "tenant-2")
        self.service.delete_role("reviewer", force=True)
        self.assertEqual(self.service.list_assignments(), [])

    def test_delete_parent_role_without_force_rejected(self) -> None:
        self.service.create_role("parent", "Parent")
        self.service.create_role("child", "Child", parent_role_ids=["parent"])
        with self.assertRaises(RoleInUseError) as context:
            self.service.delete_role("parent")
        self.assertEqual(context.exception.child_roles, ("child",))
        self.assertIsNotNone(self.service.find_role("parent"))

    def test_delete_parent_role_with_force_unlinks_children(self) -> None:
        self.service.create_role("parent", "Parent")
        self.service.create_role("child", "Child", parent_role_ids=["parent"])
        self.service.delete_role("parent", force=True)
        self.assertIsNone(self.service.find_role("parent"))
        self.assertEqual(self.service.get_role("child").parent_role_ids, frozenset())

    def test_delete_parent_role_with_assignments_and_children_force(self) -> None:
        self.service.create_role("parent", "Parent")
        self.service.create_role("child", "Child", parent_role_ids=["parent"])
        self.service.assign_role("alice", "parent", "tenant-1")
        self.service.delete_role("parent", force=True)
        self.assertEqual(self.service.list_assignments(), [])
        self.assertEqual(self.service.get_role("child").parent_role_ids, frozenset())


class ServiceAssignmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.service = RbacService(clock=self.clock)
        self.service.create_role("viewer", "Viewer", ["workflow:read"])
        self.service.create_role("editor", "Editor", ["workflow:write"], parent_role_ids=["viewer"])

    def test_assign_role_uses_clock(self) -> None:
        assignment = self.service.assign_role("alice", "editor", "tenant-1", granted_by="admin")
        self.assertEqual(assignment.granted_at, T0)
        self.assertEqual(assignment.granted_by, "admin")
        self.assertIsNone(assignment.workspace_id)
        self.assertIsNone(assignment.expires_at)

    def test_assign_role_from_model(self) -> None:
        model = RoleAssignment("alice", "viewer", "tenant-1", "admin", T0)
        self.assertEqual(self.service.assign_role(model), model)

    def test_assign_role_rejects_mixed_model_and_fields(self) -> None:
        model = RoleAssignment("alice", "viewer", "tenant-1", "admin", T0)
        with self.assertRaises(RbacValidationError):
            self.service.assign_role(model, tenant_id="tenant-2")

    def test_assign_role_requires_role_and_tenant(self) -> None:
        with self.assertRaises(RbacValidationError):
            self.service.assign_role("alice", None, "tenant-1")
        with self.assertRaises(RbacValidationError):
            self.service.assign_role("alice", "viewer", None)

    def test_assign_unknown_role_raises(self) -> None:
        with self.assertRaises(UnknownRoleError):
            self.service.assign_role("alice", "missing", "tenant-1")

    def test_assign_duplicate_raises(self) -> None:
        self.service.assign_role("alice", "viewer", "tenant-1")
        with self.assertRaises(DuplicateAssignmentError):
            self.service.assign_role("alice", "viewer", "tenant-1")

    def test_assign_same_role_other_tenant_allowed(self) -> None:
        first = self.service.assign_role("alice", "viewer", "tenant-1")
        second = self.service.assign_role("alice", "viewer", "tenant-2")
        self.assertNotEqual(first.tenant_id, second.tenant_id)

    def test_assign_same_role_other_workspace_allowed(self) -> None:
        first = self.service.assign_role("alice", "viewer", "tenant-1", workspace_id="ws-1")
        second = self.service.assign_role("alice", "viewer", "tenant-1", workspace_id="ws-2")
        self.assertNotEqual(first.workspace_id, second.workspace_id)

    def test_assign_expiry_and_revoke_by_handles(self) -> None:
        expires = T0 + timedelta(hours=1)
        item = self.service.assign_role(
            "alice",
            "viewer",
            "tenant-1",
            expires_at=expires,
        )
        self.assertEqual(item.expires_at, expires)
        self.assertEqual(
            self.service.revoke_role("alice", "viewer", "tenant-1"),
            item,
        )
        self.assertEqual(self.service.list_assignments(), [])

    def test_revoke_assignment_and_revoke_aliases(self) -> None:
        first = self.service.assign_role("alice", "viewer", "tenant-1")
        second = self.service.assign_role("bob", "viewer", "tenant-1")
        self.assertEqual(self.service.revoke_assignment("alice", "viewer", "tenant-1"), first)
        self.assertEqual(self.service.revoke("bob", "viewer", "tenant-1"), second)

    def test_revoke_assignment_from_model(self) -> None:
        item = self.service.assign_role("alice", "viewer", "tenant-1")
        self.assertEqual(self.service.revoke_assignment(item), item)

    def test_revoke_requires_arguments(self) -> None:
        with self.assertRaises(RbacValidationError):
            self.service.revoke_role("alice")
        with self.assertRaises(RbacValidationError):
            self.service.revoke_role("alice", "viewer")

    def test_revoke_missing_assignment_raises(self) -> None:
        with self.assertRaises(AssignmentNotFoundError):
            self.service.revoke_role("alice", "viewer", "tenant-1")

    def test_revoke_workspace_scoped_assignment(self) -> None:
        item = self.service.assign_role("alice", "viewer", "tenant-1", workspace_id="ws-1")
        self.assertEqual(
            self.service.revoke_role("alice", "viewer", "tenant-1", workspace_id="ws-1"),
            item,
        )

    def test_list_assignments_per_subject(self) -> None:
        alice = self.service.assign_role("alice", "viewer", "tenant-1")
        bob = self.service.assign_role("bob", "editor", "tenant-1")
        self.assertEqual(self.service.list_assignments("alice"), [alice])
        self.assertEqual(self.service.list_assignments("bob"), [bob])
        self.assertEqual(self.service.list_assignments("carol"), [])

    def test_list_assignments_per_tenant(self) -> None:
        first = self.service.assign_role("alice", "viewer", "tenant-1")
        second = self.service.assign_role("bob", "viewer", "tenant-2")
        self.assertEqual(self.service.list_assignments(tenant_id="tenant-1"), [first])
        self.assertEqual(self.service.list_assignments(tenant_id="tenant-2"), [second])
        self.assertEqual(len(self.service.list_assignments()), 2)

    def test_list_assignments_per_subject_and_tenant(self) -> None:
        target = self.service.assign_role("alice", "viewer", "tenant-1")
        self.service.assign_role("alice", "viewer", "tenant-2")
        self.service.assign_role("bob", "viewer", "tenant-1")
        self.assertEqual(
            self.service.list_assignments(subject_id="alice", tenant_id="tenant-1"),
            [target],
        )

    def test_list_assignments_expired_filter_boundary(self) -> None:
        expires = T0 + timedelta(minutes=1)
        self.service.assign_role("alice", "viewer", "tenant-1", expires_at=expires)
        self.assertEqual(
            len(self.service.list_assignments(include_expired=False, now=expires - timedelta(seconds=1))),
            1,
        )
        self.assertEqual(
            self.service.list_assignments(include_expired=False, now=expires),
            [],
        )

    def test_list_assignments_workspace_filter(self) -> None:
        scoped = self.service.assign_role("alice", "viewer", "tenant-1", workspace_id="ws-1")
        self.service.assign_role("alice", "viewer", "tenant-1")
        self.assertEqual(
            self.service.list_assignments(tenant_id="tenant-1", workspace_id="ws-1"),
            [scoped],
        )

    def test_list_assignments_validates_filters(self) -> None:
        with self.assertRaises(RbacValidationError):
            self.service.list_assignments(subject_id="bad id")
        with self.assertRaises(RbacValidationError):
            self.service.list_assignments(tenant_id="bad id")
        with self.assertRaises(RbacValidationError):
            self.service.list_assignments(workspace_id="bad id")


class ServiceEvaluationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.service = RbacService(clock=self.clock)
        self.service.seed_default_roles()

    def test_check_convenience_keyword_form(self) -> None:
        self.service.assign_role("alice", "editor", "tenant-1")
        decision = self.service.check("alice", "workflow:read", "tenant-1")
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.evaluated_at, T0)

    def test_check_convenience_request_form(self) -> None:
        self.service.assign_role("alice", "editor", "tenant-1")
        request = AccessRequest("alice", "workflow:write", "tenant-1")
        self.assertTrue(self.service.check(request).allowed)

    def test_check_rejects_mixed_request_and_fields(self) -> None:
        request = AccessRequest("alice", "workflow:read", "tenant-1")
        with self.assertRaises(RbacValidationError):
            self.service.check(request, tenant_id="tenant-1")

    def test_check_rejects_duplicate_subject(self) -> None:
        with self.assertRaises(RbacValidationError):
            self.service.check("alice", "workflow:read", "tenant-1", subject_id="bob")

    def test_check_requires_subject_permission_tenant(self) -> None:
        with self.assertRaises(RbacValidationError):
            self.service.check(None, "workflow:read", "tenant-1")
        with self.assertRaises(RbacValidationError):
            self.service.check("alice", None, "tenant-1")
        with self.assertRaises(RbacValidationError):
            self.service.check("alice", "workflow:read", None)

    def test_check_passes_owner_context_and_workspace(self) -> None:
        self.service.create_role("own_reader", "Own Reader", ["workflow:read:own"])
        self.service.assign_role("alice", "own_reader", "tenant-1", workspace_id="ws-1")
        allowed = self.service.check(
            "alice",
            "workflow:read:own",
            "tenant-1",
            resource_owner_id="alice",
            workspace_id="ws-1",
            context={"request_id": "r1"},
        )
        denied = self.service.check(
            "alice",
            "workflow:read:own",
            "tenant-1",
            resource_owner_id="bob",
            workspace_id="ws-1",
        )
        self.assertTrue(allowed.allowed)
        self.assertFalse(denied.allowed)

    def test_effective_permissions_via_service(self) -> None:
        self.service.assign_role("alice", "viewer", "tenant-1")
        effective = self.service.effective_permissions("alice", "tenant-1")
        self.assertIn(Permission("workflow:read"), effective)
        self.assertIn(Permission("member:read"), effective)
        self.assertNotIn(Permission("workflow:write"), effective)

    def test_effective_permissions_expires_at_clock_boundary(self) -> None:
        self.service.assign_role(
            "alice",
            "viewer",
            "tenant-1",
            expires_at=T0 + timedelta(seconds=30),
        )
        self.clock.advance(seconds=29)
        self.assertNotEqual(self.service.effective_permissions("alice", "tenant-1"), frozenset())
        self.clock.advance(seconds=1)
        self.assertEqual(self.service.effective_permissions("alice", "tenant-1"), frozenset())

    def test_service_exposes_policy_aliases(self) -> None:
        self.assertIs(self.service.engine, self.service.policy)
        self.assertIsInstance(self.service.store, InMemoryRbacStore)
        self.assertEqual(self.service.now(), T0)

    def test_service_accepts_existing_policy(self) -> None:
        policy = PolicyEngine(clock=self.clock)
        service = RbacService(policy=policy)
        self.assertIs(service.policy, policy)

    def test_service_rejects_invalid_policy(self) -> None:
        with self.assertRaises(RbacValidationError):
            RbacService(policy="invalid")  # type: ignore[arg-type]

    def test_service_accepts_shared_store(self) -> None:
        store = InMemoryRbacStore()
        service = RbacService(store=store, clock=self.clock)
        service.create_role("viewer", "Viewer")
        self.assertIsNotNone(store.get_role("viewer"))

    def test_service_max_depth_is_forwarded(self) -> None:
        service = RbacService(max_depth=1)
        service.create_role("a", "A")
        service.create_role("b", "B", parent_role_ids=["a"])
        with self.assertRaises(RoleDepthExceededError):
            service.create_role("c", "C", parent_role_ids=["b"])

    def test_workspace_scoped_check_isolation(self) -> None:
        self.service.assign_role("alice", "editor", "tenant-1", workspace_id="ws-1")
        self.assertTrue(
            self.service.check("alice", "workflow:write", "tenant-1", workspace_id="ws-1").allowed
        )
        self.assertFalse(
            self.service.check("alice", "workflow:write", "tenant-1", workspace_id="ws-2").allowed
        )
        self.assertFalse(self.service.check("alice", "workflow:write", "tenant-2").allowed)


class SeedRoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = RbacService(clock=FakeClock())

    def test_default_role_definitions_shape(self) -> None:
        definitions = default_role_definitions()
        self.assertEqual([role.id for role in definitions], ["viewer", "editor", "admin", "owner"])
        self.assertTrue(all(role.system for role in definitions))
        self.assertEqual(
            [role.parent_role_ids for role in definitions],
            [
                frozenset(),
                frozenset({"viewer"}),
                frozenset({"editor"}),
                frozenset({"admin"}),
            ],
        )

    def test_seed_default_roles_returns_four_roles(self) -> None:
        seeded = self.service.seed_default_roles()
        self.assertEqual([role.id for role in seeded], ["viewer", "editor", "admin", "owner"])
        self.assertEqual(len(self.service.list_roles()), 4)

    def test_seed_default_roles_is_idempotent(self) -> None:
        first = self.service.seed_default_roles()
        second = self.service.seed_default_roles()
        self.assertEqual(first, second)
        self.assertEqual(len(self.service.list_roles()), 4)

    def test_seed_rejects_conflicting_custom_role(self) -> None:
        self.service.create_role("owner", "Custom Owner")
        with self.assertRaises(DuplicateRoleError):
            self.service.seed_default_roles()
        self.assertEqual(self.service.find_role("viewer"), None)

    def test_viewer_permissions(self) -> None:
        roles = {role.id: role for role in self.service.seed_default_roles()}
        viewer = roles["viewer"]
        for permission in (
            "workspace:read",
            "member:read",
            "workflow:read",
            "run:read",
            "template:read",
            "schedule:read",
            "webhook:read",
        ):
            with self.subTest(permission=permission):
                self.assertIn(Permission(permission), viewer.permissions)
        self.assertNotIn(Permission("workflow:write"), viewer.permissions)
        self.assertNotIn(Permission("workspace:delete"), viewer.permissions)

    def test_editor_permissions(self) -> None:
        roles = {role.id: role for role in self.service.seed_default_roles()}
        editor = roles["editor"]
        for permission in (
            "workflow:write",
            "workflow:execute",
            "run:execute",
            "run:cancel",
            "schedule:write",
            "webhook:write",
            "template:write",
        ):
            with self.subTest(permission=permission):
                self.assertIn(Permission(permission), editor.permissions)
        self.assertNotIn(Permission("workflow:delete"), editor.permissions)
        self.assertNotIn(Permission("member:write"), editor.permissions)

    def test_admin_permissions(self) -> None:
        roles = {role.id: role for role in self.service.seed_default_roles()}
        admin = roles["admin"]
        for permission in (
            "workflow:delete",
            "workspace:write",
            "member:write",
            "credential:read",
            "credential:write",
            "plugin:read",
            "plugin:write",
        ):
            with self.subTest(permission=permission):
                self.assertIn(Permission(permission), admin.permissions)
        self.assertNotIn(Permission("workspace:delete"), admin.permissions)

    def test_owner_permissions_include_global_wildcard(self) -> None:
        roles = {role.id: role for role in self.service.seed_default_roles()}
        owner = roles["owner"]
        self.assertIn(Permission("workspace:delete"), owner.permissions)
        self.assertIn(Permission("plugin:install"), owner.permissions)
        self.assertIn(Permission("*:*"), owner.permissions)

    def test_seed_inheritance_effective_permissions(self) -> None:
        self.service.seed_default_roles()
        self.service.assign_role("v", "viewer", "tenant-1")
        self.service.assign_role("e", "editor", "tenant-1")
        self.service.assign_role("a", "admin", "tenant-1")
        self.service.assign_role("o", "owner", "tenant-1")
        viewer = self.service.effective_permissions("v", "tenant-1")
        editor = self.service.effective_permissions("e", "tenant-1")
        admin = self.service.effective_permissions("a", "tenant-1")
        owner = self.service.effective_permissions("o", "tenant-1")
        self.assertTrue(viewer < editor)
        self.assertTrue(editor < admin)
        self.assertTrue(admin < owner)

    def test_seed_role_access_matrix(self) -> None:
        self.service.seed_default_roles()
        cases = [
            ("viewer", "workflow:read", True),
            ("viewer", "workflow:write", False),
            ("editor", "workflow:write", True),
            ("editor", "member:write", False),
            ("admin", "member:write", True),
            ("admin", "workspace:delete", False),
            ("owner", "workspace:delete", True),
            ("owner", "future:permission", True),
        ]
        for index, (role_id, permission, expected) in enumerate(cases):
            subject = f"user-{index}"
            self.service.assign_role(subject, role_id, "tenant-1")
            with self.subTest(role=role_id, permission=permission):
                self.assertIs(
                    self.service.check(subject, permission, "tenant-1").allowed,
                    expected,
                )

    def test_default_role_descriptions_present(self) -> None:
        for role in self.service.seed_default_roles():
            with self.subTest(role=role.id):
                self.assertTrue(role.description)


class ExportImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.service = RbacService(clock=self.clock)
        self.service.seed_default_roles()
        self.service.create_role(
            "auditor",
            "Auditor",
            ["audit:read", "workflow:read"],
            denied_permissions=["workflow:delete"],
            description="Read-only auditor",
        )
        self.assignment = self.service.assign_role(
            "alice",
            "auditor",
            "tenant-1",
            workspace_id="ws-1",
            granted_by="admin",
            expires_at=T0 + timedelta(days=30),
        )
        self.service.assign_role("bob", "viewer", "tenant-1", granted_by="admin")
        self.service.assign_role("carol", "editor", "tenant-2", granted_by="root")

    def test_export_state_shape_and_json_serializability(self) -> None:
        state = self.service.export_state()
        self.assertEqual(state["schema_version"], 1)
        self.assertEqual([role["id"] for role in state["roles"]], ["admin", "auditor", "editor", "owner", "viewer"])
        self.assertEqual(len(state["assignments"]), 3)
        encoded = json.dumps(state, sort_keys=True)
        self.assertEqual(json.loads(encoded), state)

    def test_export_state_is_deterministic(self) -> None:
        self.assertEqual(self.service.export_state(), self.service.export_state())

    def test_import_state_round_trip_dict(self) -> None:
        state = self.service.export_state()
        restored = RbacService(clock=self.clock)
        restored.import_state(copy.deepcopy(state))
        self.assertEqual(restored.export_state(), state)
        self.assertEqual(restored.get_role("auditor"), self.service.get_role("auditor"))
        self.assertEqual(restored.list_assignments(), self.service.list_assignments())

    def test_import_state_round_trip_json_string(self) -> None:
        state = self.service.export_state()
        restored = RbacService(clock=self.clock)
        restored.import_state(json.dumps(state))
        self.assertEqual(restored.export_state(), state)

    def test_import_state_round_trip_bytes(self) -> None:
        state = self.service.export_state()
        restored = RbacService(clock=self.clock)
        restored.import_state(json.dumps(state).encode("utf-8"))
        self.assertEqual(restored.export_state(), state)

    def test_import_state_preserves_evaluation(self) -> None:
        state = self.service.export_state()
        restored = RbacService(clock=self.clock)
        restored.import_state(state)
        self.assertTrue(
            restored.check(
                "alice",
                "audit:read",
                "tenant-1",
                workspace_id="ws-1",
            ).allowed
        )
        self.assertTrue(restored.check("bob", "workflow:read", "tenant-1").allowed)
        self.assertTrue(restored.check("carol", "workflow:write", "tenant-2").allowed)
        self.assertFalse(restored.check("carol", "workflow:write", "tenant-1").allowed)
        self.assertFalse(restored.check("alice", "workflow:delete", "tenant-1").allowed)

    def test_import_state_preserves_expiry_boundary(self) -> None:
        restored = RbacService(clock=self.clock)
        restored.import_state(self.service.export_state())
        expires = T0 + timedelta(days=30)
        expired = restored.check(
            AccessRequest("alice", "audit:read", "tenant-1", workspace_id="ws-1"),
            now=expires,
        )
        self.assertFalse(expired.allowed)

    def test_import_state_merge_mode(self) -> None:
        target = RbacService(clock=self.clock)
        target.create_role("existing", "Existing", ["run:read"])
        target.assign_role("bob", "existing", "tenant-1")
        state = self.service.export_state()
        target.import_state(state, replace=False)
        self.assertIsNotNone(target.find_role("existing"))
        self.assertIsNotNone(target.find_role("auditor"))
        self.assertEqual(len(target.list_assignments()), 4)

    def test_import_state_merge_rejects_duplicate_role(self) -> None:
        target = RbacService(clock=self.clock)
        target.create_role("auditor", "Conflict")
        before = target.export_state()
        with self.assertRaises(StateImportError) as context:
            target.import_state(self.service.export_state(), replace=False)
        self.assertEqual(context.exception.reason, "duplicate_role")
        self.assertEqual(target.export_state(), before)

    def test_import_state_merge_rejects_duplicate_assignment(self) -> None:
        target = RbacService(clock=self.clock)
        target.import_state(self.service.export_state())
        desired = target.export_state()
        desired["roles"] = []
        desired["assignments"] = [
            {
                "subject_id": "bob",
                "role_id": "viewer",
                "tenant_id": "tenant-1",
                "workspace_id": None,
                "granted_by": "admin",
                "granted_at": T0.isoformat(),
                "expires_at": None,
            }
        ]
        before = target.export_state()
        with self.assertRaises(StateImportError) as context:
            target.import_state(desired, replace=False)
        self.assertEqual(context.exception.reason, "duplicate_assignment")
        self.assertEqual(target.export_state(), before)

    def test_import_state_replace_is_atomic_on_invalid_roles(self) -> None:
        before = self.service.export_state()
        corrupted = self.service.export_state()
        corrupted["roles"][0]["parent_role_ids"] = ["missing"]
        with self.assertRaises(StateImportError):
            self.service.import_state(corrupted)
        self.assertEqual(self.service.export_state(), before)

    def test_import_rejects_invalid_json(self) -> None:
        with self.assertRaises(StateImportError) as context:
            self.service.import_state("{not json")
        self.assertEqual(context.exception.reason, "invalid_json")

    def test_import_rejects_invalid_utf8(self) -> None:
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(b"\xff\xfe")
        self.assertEqual(context.exception.reason, "invalid_encoding")

    def test_import_rejects_json_root_not_object(self) -> None:
        for raw in ("[]", "1", '"state"', "null"):
            with self.subTest(raw=raw):
                with self.assertRaises(StateImportError) as context:
                    self.service.import_state(raw)
                self.assertEqual(context.exception.reason, "invalid_root")

    def test_import_rejects_unsupported_state_type(self) -> None:
        for value in (123, [], None):
            with self.subTest(value=value):
                with self.assertRaises(StateImportError) as context:
                    self.service.import_state(value)  # type: ignore[arg-type]
                self.assertEqual(context.exception.reason, "invalid_type")

    def test_import_rejects_unsupported_schema_version(self) -> None:
        for version in (2, 0, "1", True, None):
            corrupted = self.service.export_state()
            corrupted["schema_version"] = version
            with self.subTest(version=version):
                with self.assertRaises(StateImportError) as context:
                    self.service.import_state(corrupted)
                self.assertEqual(context.exception.reason, "unsupported_version")

    def test_import_accepts_missing_schema_version(self) -> None:
        state = self.service.export_state()
        del state["schema_version"]
        restored = RbacService(clock=self.clock)
        restored.import_state(state)
        self.assertEqual(len(restored.list_roles()), 5)

    def test_import_rejects_missing_or_nonlist_roles(self) -> None:
        state = self.service.export_state()
        del state["roles"]
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(state)
        self.assertEqual(context.exception.reason, "invalid_roles")
        state = self.service.export_state()
        state["roles"] = {}
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_nonobject_role_entry(self) -> None:
        state = self.service.export_state()
        state["roles"].append("bad")
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(state)
        self.assertEqual(context.exception.reason, "invalid_role")

    def test_import_rejects_unknown_role_field(self) -> None:
        state = self.service.export_state()
        state["roles"][0]["unexpected"] = True
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(state)
        self.assertEqual(context.exception.reason, "unknown_field")

    def test_import_rejects_nonstring_role_permissions(self) -> None:
        state = self.service.export_state()
        state["roles"][0]["permissions"] = [1]
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(state)
        self.assertEqual(context.exception.reason, "invalid_permissions")

    def test_import_rejects_malformed_permission(self) -> None:
        state = self.service.export_state()
        state["roles"][0]["permissions"] = ["BAD"]
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(state)
        self.assertEqual(context.exception.reason, "invalid_role")
        self.assertIn("cause_code", context.exception.details)

    def test_import_rejects_malformed_denied_permissions(self) -> None:
        state = self.service.export_state()
        state["roles"][0]["denied_permissions"] = ["BAD"]
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_malformed_parents(self) -> None:
        for value in ("viewer", [1], None):
            state = self.service.export_state()
            state["roles"][0]["parent_role_ids"] = value
            with self.subTest(value=value):
                with self.assertRaises(StateImportError) as context:
                    self.service.import_state(state)
                self.assertEqual(context.exception.reason, "invalid_parents")

    def test_import_rejects_duplicate_role_ids(self) -> None:
        state = self.service.export_state()
        state["roles"].append(copy.deepcopy(state["roles"][0]))
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(state)
        self.assertEqual(context.exception.reason, "duplicate_role")

    def test_import_rejects_invalid_role_id_or_name(self) -> None:
        state = self.service.export_state()
        state["roles"][0]["id"] = "bad id"
        with self.assertRaises(StateImportError):
            self.service.import_state(state)
        state = self.service.export_state()
        state["roles"][0]["name"] = ""
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_role_cycle(self) -> None:
        state = self.service.export_state()
        by_id = {role["id"]: role for role in state["roles"]}
        by_id["viewer"]["parent_role_ids"] = ["editor"]
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_missing_or_nonlist_assignments(self) -> None:
        state = self.service.export_state()
        del state["assignments"]
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(state)
        self.assertEqual(context.exception.reason, "invalid_assignments")
        state = self.service.export_state()
        state["assignments"] = None
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_nonobject_assignment(self) -> None:
        state = self.service.export_state()
        state["assignments"].append(42)
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(state)
        self.assertEqual(context.exception.reason, "invalid_assignment")

    def test_import_rejects_unknown_assignment_field(self) -> None:
        state = self.service.export_state()
        state["assignments"][0]["extra"] = "x"
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(state)
        self.assertEqual(context.exception.reason, "unknown_field")

    def test_import_rejects_assignment_unknown_role(self) -> None:
        state = self.service.export_state()
        state["assignments"][0]["role_id"] = "ghost"
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_assignment_invalid_identifier(self) -> None:
        state = self.service.export_state()
        state["assignments"][0]["subject_id"] = "bad id"
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_invalid_timestamps(self) -> None:
        for field_name, value in (
            ("granted_at", "not-a-time"),
            ("granted_at", None),
            ("granted_at", 123),
            ("expires_at", "2026-99-99T00:00:00Z"),
            ("expires_at", 123),
        ):
            state = self.service.export_state()
            state["assignments"][0][field_name] = value
            with self.subTest(field=field_name, value=value):
                with self.assertRaises(StateImportError):
                    self.service.import_state(state)

    def test_import_accepts_z_suffix_timestamp(self) -> None:
        state = self.service.export_state()
        state["assignments"][0]["granted_at"] = "2026-12-31T12:00:00Z"
        restored = RbacService(clock=self.clock)
        restored.import_state(state)
        self.assertEqual(restored.list_assignments()[0].granted_at, T0)

    def test_import_rejects_expiry_before_granted(self) -> None:
        state = self.service.export_state()
        state["assignments"][0]["granted_at"] = "2026-12-31T12:00:00+00:00"
        state["assignments"][0]["expires_at"] = "2026-12-30T12:00:00+00:00"
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_import_rejects_duplicate_assignment(self) -> None:
        state = self.service.export_state()
        state["assignments"].append(copy.deepcopy(state["assignments"][0]))
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(state)
        self.assertEqual(context.exception.reason, "duplicate_assignment")

    def test_import_rejects_empty_assignment_workspace_type(self) -> None:
        state = self.service.export_state()
        state["assignments"][0]["workspace_id"] = 123
        with self.assertRaises(StateImportError):
            self.service.import_state(state)

    def test_failed_import_preserves_existing_state(self) -> None:
        before = self.service.export_state()
        corrupted = self.service.export_state()
        corrupted["assignments"][0]["role_id"] = "ghost"
        with self.assertRaises(StateImportError):
            self.service.import_state(corrupted)
        self.assertEqual(self.service.export_state(), before)

    def test_state_import_error_has_structured_details(self) -> None:
        corrupted = self.service.export_state()
        corrupted["roles"][0]["permissions"] = ["BAD"]
        with self.assertRaises(StateImportError) as context:
            self.service.import_state(corrupted)
        error = context.exception
        self.assertEqual(error.code, "RBAC_STATE_IMPORT_INVALID")
        self.assertEqual(error.field, "roles")
        self.assertEqual(error.details["reason"], "invalid_role")
        self.assertEqual(error.to_dict()["code"], "RBAC_STATE_IMPORT_INVALID")

    def test_export_import_empty_state(self) -> None:
        empty = RbacService(clock=self.clock)
        state = empty.export_state()
        self.assertEqual(state, {"schema_version": 1, "roles": [], "assignments": []})
        restored = RbacService(clock=self.clock)
        restored.import_state(state)
        self.assertEqual(restored.export_state(), state)

    def test_import_replaces_existing_content(self) -> None:
        target = RbacService(clock=self.clock)
        target.seed_default_roles()
        target.create_role("stale", "Stale")
        target.assign_role("stale-user", "stale", "tenant-1")
        target.import_state(self.service.export_state())
        self.assertIsNone(target.find_role("stale"))
        self.assertEqual(target.export_state(), self.service.export_state())


if __name__ == "__main__":
    unittest.main()
